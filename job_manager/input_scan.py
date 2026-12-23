"""Read the resources an input file already asks for.

Every quantum chemistry input states its own memory and core request, and the
user has just typed those numbers once. Asking them to type them again into the
submit wizard -- so that the helper queue knows what to reserve -- is asking
them to keep two copies of one fact in step, and the copy the scheduler uses is
the one they will forget.

So the wizard reads the input instead. What comes back is a *request*, not a
measurement: it is what the program was told to use, which is exactly what a
queue needs to decide what can run alongside what.

**ORCA states memory per core**, and that is the trap in this file. ``%maxcore
3000`` with ``%pal nprocs 8`` is a 24 GB job, not a 3 GB one. Reading it as a
total would let three of them onto a 32 GB machine and the operating system
would kill two of them hours later.

Nothing here is guessed. A format that does not state a resource returns 0 for
it, and 0 means "no request" everywhere downstream -- a job that asks for
nothing waits for nothing, which is the safe direction when the alternative is
inventing a number.
"""

from __future__ import annotations

import codecs
import logging
import re
from typing import NamedTuple, Tuple

#: Enough of a file to hold any header block, and small enough that scanning a
#: directory of inputs costs nothing. Every directive here is in the preamble.
MAX_BYTES = 200_000


class Resources(NamedTuple):
    """What an input asks for. 0 means it did not say."""

    memory_mb: int = 0
    cores: int = 0
    #: Which format was recognised, for the line shown to the user.
    program: str = ""
    #: ``memory_mb`` is for each process rather than for the whole job.
    per_process: bool = False

    def total_memory_mb(self, processes: int) -> int:
        """Memory for the whole job when it runs as ``processes`` processes."""
        return self.memory_mb * (max(1, int(processes or 1)) if self.per_process else 1)

    @property
    def found(self) -> bool:
        return bool(self.memory_mb or self.cores)


def _int(text: str) -> int:
    try:
        return int(float(text))
    except (TypeError, ValueError, OverflowError):
        return 0


#: Bytes per unit. Quantum chemistry sizes memory in *words* of eight bytes as
#: often as in bytes, and a unit-less figure in a Gaussian ``%mem`` is words --
#: so ``%mem=1000000`` is 7.6 MB, not a gigabyte. Reading it as the latter
#: would have the job reserve a machine it never needed.
_BYTES_PER_UNIT = {
    "": 8,
    "W": 8,
    "WORD": 8,
    "WORDS": 8,
    "KW": 8 * 1024,
    "MW": 8 * 1024**2,
    "GW": 8 * 1024**3,
    "B": 1,
    "KB": 1024,
    "K": 1024,
    "MB": 1024**2,
    "M": 1024**2,
    "GB": 1024**3,
    "G": 1024**3,
    "TB": 1024**4,
    "T": 1024**4,
    # Psi4 also takes the IEC spellings.
    "KIB": 1024,
    "MIB": 1024**2,
    "GIB": 1024**3,
    "TIB": 1024**4,
}


def _unit_to_mb(value: float, unit: str) -> int:
    """A size with a unit, in megabytes. 0 for a unit that is not one."""
    per_unit = _BYTES_PER_UNIT.get(unit.strip().upper())
    if per_unit is None:
        return 0
    return int(value * per_unit / (1024 * 1024))


# --- ORCA -------------------------------------------------------------------

#: ORCA takes a value after a space or an ``=``; both are written in practice.
_ORCA_MAXCORE = re.compile(r"^\s*%\s*maxcore(?:\s*=\s*|\s+)(\d+)", re.IGNORECASE | re.MULTILINE)
_ORCA_NPROCS = re.compile(
    r"^[^#\n]*%\s*pal\b(?:(?!\bend\b).)*?\bnprocs(?:\s*=\s*|\s+)(\d+)",
    re.IGNORECASE | re.DOTALL | re.MULTILINE,
)
_ORCA_PAL_BANG = re.compile(r"^\s*!.*?\bpal(\d+)\b", re.IGNORECASE | re.MULTILINE)


def _orca(text: str) -> Resources:
    maxcore = _ORCA_MAXCORE.search(text)
    nprocs = _ORCA_NPROCS.search(text)
    if not nprocs:
        nprocs = _ORCA_PAL_BANG.search(text)
    if not maxcore and not nprocs:
        return Resources()
    cores = _int(nprocs.group(1)) if nprocs else 0
    # Per core, not total. The whole reason this module documents itself.
    per_core = _int(maxcore.group(1)) if maxcore else 0
    return Resources(per_core * max(1, cores), cores, "ORCA")


# --- Gaussian ---------------------------------------------------------------

_GAUSSIAN_MEM = re.compile(r"^\s*%\s*mem\s*=\s*(\d+(?:\.\d+)?)\s*([a-z]*)", re.IGNORECASE | re.M)
_GAUSSIAN_NPROC = re.compile(r"^\s*%\s*nproc(?:shared|linda)?\s*=\s*(\d+)", re.IGNORECASE | re.M)
#: ``%CPU=0-7`` pins Gaussian to a list of CPUs instead of giving a count. The
#: list is numbers and ``a-b`` ranges, a range optionally with a ``/step``.
_GAUSSIAN_CPU = re.compile(r"^\s*%\s*cpu\s*=\s*([0-9,\-/ \t]+)", re.IGNORECASE | re.M)
_GAUSSIAN_CPU_ITEM = re.compile(r"^(\d+)(?:-(\d+)(?:/(\d+))?)?$")


def _gaussian_cpu_count(spec: str) -> int:
    """How many CPUs a ``%CPU=`` list names. 0 for anything malformed."""
    cpus = set()
    for item in spec.replace(" ", "").replace("\t", "").split(","):
        match = _GAUSSIAN_CPU_ITEM.match(item)
        if not match:
            return 0
        first = int(match.group(1))
        last = int(match.group(2)) if match.group(2) else first
        step = int(match.group(3)) if match.group(3) else 1
        if last < first or step < 1 or last - first > 1_000_000:
            return 0
        cpus.update(range(first, last + 1, step))
    return len(cpus)


def _gaussian(text: str) -> Resources:
    memory = _GAUSSIAN_MEM.search(text)
    nproc = _GAUSSIAN_NPROC.search(text)
    cpu = None if nproc else _GAUSSIAN_CPU.search(text)
    if not memory and not nproc and not cpu:
        return Resources()
    # Gaussian's %mem is the total for the job, and its default unit is plain
    # words -- not megawords, which is the mistake that turns 7 MB into 8 TB.
    total = _unit_to_mb(float(memory.group(1)), memory.group(2) or "") if memory else 0
    if nproc:
        cores = _int(nproc.group(1))
    else:
        cores = _gaussian_cpu_count(cpu.group(1)) if cpu else 0
    return Resources(total, cores, "Gaussian")


# --- the rest ---------------------------------------------------------------

_PSI4_MEM = re.compile(r"^\s*memory\s+(\d+(?:\.\d+)?)\s*([a-z]+)", re.IGNORECASE | re.MULTILINE)
_PSI4_MARK = re.compile(r"\b(psi4|set_num_threads|energy\(|optimize\()", re.IGNORECASE)


def _psi4(text: str) -> Resources:
    memory = _PSI4_MEM.search(text)
    if not memory or not _PSI4_MARK.search(text):
        return Resources()
    return Resources(_unit_to_mb(float(memory.group(1)), memory.group(2)), 0, "Psi4")


_NWCHEM_MEM = re.compile(
    r"^\s*memory\s+(?:total\s+)?(\d+(?:\.\d+)?)\s*([a-z]+)", re.IGNORECASE | re.MULTILINE
)
_NWCHEM_MARK = re.compile(r"^\s*(geometry|task\s+\w+|start\s+\w+)", re.IGNORECASE | re.MULTILINE)


def _nwchem(text: str) -> Resources:
    memory = _NWCHEM_MEM.search(text)
    if not memory or not _NWCHEM_MARK.search(text):
        return Resources()
    # Per process, also when it says "total": that is stack, heap and global
    # memory together, "PER PROCESSOR CORE" in the NWChem manual.
    size = _unit_to_mb(float(memory.group(1)), memory.group(2))
    return Resources(size, 0, "NWChem", per_process=True)


_QCHEM_MEM = re.compile(r"^\s*mem_total\s+(\d+)", re.IGNORECASE | re.MULTILINE)


def _qchem(text: str) -> Resources:
    memory = _QCHEM_MEM.search(text)
    if not memory or "$rem" not in text.lower():
        return Resources()
    return Resources(_int(memory.group(1)), 0, "Q-Chem")


#: Order matters only in that the more distinctive formats are tried first;
#: each reader insists on a marker of its own format before claiming a file.
#: GAMESS is not read: its MWORDS is per compute process, and the process
#: count is on the rungms command line rather than in the input.
_READERS = (_orca, _gaussian, _qchem, _nwchem, _psi4)


def scan_text(text: str) -> Resources:
    """The resources stated in an input file's text."""
    # A byte-order mark is not whitespace, so a directive on the first line of
    # a file saved "with BOM" (Notepad, many Windows editors) would be missed.
    text = text.lstrip("﻿")
    for reader in _READERS:
        try:
            found = reader(text)
        except (ValueError, TypeError, OverflowError):  # a malformed number is not a crash
            logging.debug("Job Manager: input scan failed", exc_info=True)
            continue
        if found.found:
            return found
    return Resources()


def split_cores(cores: int, ntasks: int, as_tasks: bool = False) -> Tuple[int, int]:
    """``(tasks, CPUs per task)`` that together ask for ``cores``.

    Every queue multiplies the two, so an input's core count written into CPUs
    per task next to a preset's eight tasks asked for eight times as many.
    Rounded up when ``ntasks`` does not divide ``cores``: a few cores too many
    are idle, too few would run the job on cores it does not have.

    ``as_tasks`` is for a program that starts its own MPI processes on a queue
    that counts tasks: each core then has to be a task.
    """
    if as_tasks:
        return cores, 1
    ntasks = max(1, int(ntasks or 1))
    return ntasks, -(-cores // ntasks)


def scan(path: str) -> Resources:
    """The resources stated in an input file. Empty for anything unreadable."""
    try:
        # Only the front of the file: every directive here is in the preamble,
        # and a trajectory should not be read into memory to learn it says
        # nothing.
        with open(path, "rb") as handle:
            data = handle.read(MAX_BYTES)
    except OSError:
        logging.debug("Job Manager: could not read %s for a resource scan", path, exc_info=True)
        return Resources()
    return scan_text(_decode(data))


def _decode(data: bytes) -> str:
    """Text of an input file. UTF-16 is honoured when its byte-order mark says
    so -- Windows editors save it as "Unicode" -- and everything else is read
    as UTF-8 with undecodable bytes replaced."""
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16", errors="replace")
    return data.decode("utf-8-sig", errors="replace")


def format_memory(memory_mb: int) -> str:
    """Back to the spelling a user writes: 8192 -> ``8G``."""
    value = max(0, int(memory_mb or 0))
    if not value:
        return ""
    if value % 1024 == 0:
        return f"{value // 1024}G"
    return f"{value}M"


__all__ = ["MAX_BYTES", "Resources", "format_memory", "scan", "scan_text", "split_cores"]
