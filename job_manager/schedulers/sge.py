"""SGE / UGE / Grid Engine: qsub / qstat / qdel.

Same verbs as PBS but a different directive prefix and a different ``qstat``
layout, so it gets its own parser.
"""

from __future__ import annotations

import math
import re
import time
from typing import Dict, Iterable, List, Sequence

from ..models import SubmitPreset
from ..remote_paths import quote
from .base import (
    STATE_COMPLETING,
    STATE_PENDING,
    STATE_RUNNING,
    Scheduler,
    canonical_state,
    memory_request,
    register,
    requested_cores,
    user_argument,
)

_SUBMIT_RE = re.compile(r"[Yy]our job(?:-array)?\s+(\d+)")

#: One suffix letter; a bare number is bytes.
_MEMORY_UNITS = {"M": "M", "G": "G", "T": "T"}

_STATE_MAP: Dict[str, str] = {
    "QW": STATE_PENDING,
    "W": STATE_PENDING,
    "HQW": STATE_PENDING,
    "HRWQ": STATE_PENDING,
    "H": STATE_PENDING,
    "S": STATE_PENDING,
    "TS": STATE_PENDING,
    # Error states stay queued until an operator clears them; report them as
    # pending rather than inventing a terminal state the queue never reached.
    "EQW": STATE_PENDING,
    "EHQW": STATE_PENDING,
    "R": STATE_RUNNING,
    "T": STATE_RUNNING,
    "RR": STATE_RUNNING,
    "RT": STATE_RUNNING,
    "D": STATE_COMPLETING,
    "DR": STATE_COMPLETING,
    "DT": STATE_COMPLETING,
}


#: ``-pe smp 8``, in a directive or an option; of a range, the smaller end.
_PE_RE = re.compile(r"(?:^|\s)-pe\s+\S+\s+(\d+)")
_MEMORY_RE = re.compile(r"(\d+(?:\.\d+)?)([A-Za-z]?)")


def requested_slots(preset: SubmitPreset) -> int:
    """Slots of the parallel environment the preset asks for; 0 without one."""
    for text in [*(preset.extra_directives or []), preset.submit_options or ""]:
        match = _PE_RE.search(text)
        if match:
            return int(match.group(1))
    return 0


def memory_per_slot(memory: str, slots: int) -> str:
    """``24G`` for 8 slots -> ``3G``. SGE counts h_vmem once for every slot."""
    match = _MEMORY_RE.fullmatch(memory)
    if slots <= 1 or not match:
        return memory
    value, unit = float(match.group(1)), match.group(2)
    while value % slots and unit.upper() in ("T", "G"):
        value, unit = value * 1024, {"T": "G", "G": "M"}[unit.upper()]
    return f"{math.ceil(value / slots)}{unit}"


def sge_job_name(job_name: str) -> str:
    """A name ``-N`` accepts: not starting with a digit, which SGE would
    take for a job id (``-hold_jid`` accepts either)."""
    name = job_name or "job"
    return name if name[0].isalpha() else f"j{name}"


class SgeScheduler(Scheduler):
    name = "sge"
    label = "SGE / UGE"
    order = 50
    start_time_prefix = "#$ -a"
    # -hold_jid releases on the predecessor finishing, however it finished.
    chain_releases_on_failure = True

    def directives(self, job_name: str, preset: SubmitPreset, log_file: str) -> List[str]:
        lines = [
            f"#$ -N {sge_job_name(job_name)}",
            f"#$ -o {log_file}",
            "#$ -j y",
            "#$ -cwd",
            "#$ -S /bin/bash",
        ]
        if preset.walltime:
            lines.append(f"#$ -l h_rt={preset.walltime}")
        if preset.memory:
            memory = memory_request(preset.memory, _MEMORY_UNITS, "M")
            lines.append(f"#$ -l h_vmem={memory_per_slot(memory, requested_slots(preset))}")
        if preset.queue:
            lines.append(f"#$ -q {preset.queue}")
        if preset.account:
            lines.append(f"#$ -A {preset.account}")
        # The parallel environment name is site-specific; anything beyond a
        # plain serial job belongs in the preset's extra directives.
        return lines

    def request_warning(self, preset: SubmitPreset, host_options: str = "") -> str:
        cores = requested_cores(preset)
        # A site that sells whole nodes by resource type (-l f_node=1) has no -pe.
        asked = [*(preset.extra_directives or []), preset.submit_options or "", host_options or ""]
        if cores <= 1 or any(re.search(r"(?:^|\s)-(?:pe|l)\s", text) for text in asked):
            return ""
        return (
            f"SGE is not told about the {cores} cores: its parallel environment has a name "
            "of its own at every site. Without it the job gets one slot. Add a line such as "
            f"'#$ -pe smp {cores}' to the extra directives."
        )

    def submit_command(
        self, script_name: str, log_file: str, extra_args: Sequence[str] = ()
    ) -> str:
        # Quoted for the reason cancel_command gives: safe_relative_name
        # permits spaces and semicolons, and this string is run by a shell.
        return " ".join(["qsub", *extra_args, quote(script_name)])

    def parse_submit_output(self, stdout: str, stderr: str) -> str:
        match = _SUBMIT_RE.search(f"{stdout}\n{stderr}")
        return match.group(1) if match else ""

    def status_command(self, username: str, job_ids: Iterable[str]) -> str:
        return f"qstat -u {user_argument(username)}"

    def parse_status(self, stdout: str) -> Dict[str, str]:
        states: Dict[str, str] = {}
        for line in (stdout or "").splitlines():
            parts = line.split()
            if len(parts) < 5 or not parts[0].isdigit():
                continue
            # job-ID prior name user state ...
            states[parts[0]] = canonical_state(parts[4], _STATE_MAP)
        return states

    def start_time_directives(self, start_after: float) -> List[str]:
        target = int(start_after or 0)
        if target <= 0:
            return []
        # SGE -a takes [[CC]YY]MMDDhhmm[.SS].
        #
        # Local preview only. The runner formats the epoch on the qsub host
        # before uploading the real script; see pbs.py for the same mechanism.
        return [f"#$ -a {time.strftime('%Y%m%d%H%M.%S', time.localtime(target))}"]

    def dependency_directives(self, after_id: str, any_outcome: bool = False) -> List[str]:
        after_id = str(after_id or "").strip()
        if not after_id or not self.valid_job_id(after_id):
            return []
        # SGE spells it -hold_jid, and holds on completion regardless of status,
        # so there is no afterok/afterany distinction to make here.
        return [f"#$ -hold_jid {after_id}"]

    def cancel_command(self, job_id: str) -> str:
        # Quoted: a job id is not always ours. One read from a job list file
        # would otherwise be a command the user's own account runs.
        return f"qdel {quote(job_id)}"


SGE = register(SgeScheduler())
