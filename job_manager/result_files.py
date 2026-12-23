"""Output discovery, pattern selection and contained atomic downloads."""

from __future__ import annotations

import fnmatch
import hashlib
import logging
import os
import re
import tempfile
from typing import Callable, Collection, Dict, Iterable, List, Optional, Sequence

from . import dialect, remote_paths
from .models import (
    SENTINEL_NAME,
    Job,
)
from .transport.base import Transport, TransportError

# Downloads are renamed only after a complete transfer.
PARTIAL_SUFFIX = ".moleditpy-part"


#: Files this plugin puts in the job directory itself. None of them is a
#: result: the wrapper's log holds whatever the command wrote to the terminal,
#: the sentinel holds one number, and the script is the script. Log reads
#: the log on the host, which is where it belongs.
def is_plugin_file(name: str, log_file: str = "") -> bool:
    """True for a file this plugin wrote, rather than the calculation."""
    from .job_metadata import METADATA_PREFIX, is_metadata_name
    from .models import STARTED_NAME

    leaf = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    if is_metadata_name(name) or (leaf.startswith(METADATA_PREFIX) and leaf.endswith(".tmp")):
        # The record, or a staged copy an interrupted write left behind.
        return True
    log_leaf = (log_file or "").replace("\\", "/").rsplit("/", 1)[-1]
    if log_leaf and leaf in (log_leaf, f"{log_leaf}.err"):
        return True
    return (
        leaf.startswith(SENTINEL_NAME)
        or leaf.startswith(STARTED_NAME)
        or leaf.startswith("moleditpy_run.")
        or (leaf.startswith("moleditpy_") and leaf.endswith(".log"))
    )


#: Extensions a calculation writes, best first. The order is what decides which
#: file is offered when several could be opened.
RESULT_PRIORITY = (".out", ".log", ".fchk", ".hess", ".molden", ".cube", ".xyz")


def likely_outputs(names: Sequence[str], log_file: str = "") -> List[str]:
    """The files worth offering, best extension and then shallowest first;
    never the plugin's own.

    Used to preselect: the Open Result window opens on one of these, and the
    download chooser ticks them when the fetch patterns matched nothing at all
    -- which is the case it exists for. ``job.log`` is excluded however the
    ranking falls, because it is this plugin's file: the outputs the user cares
    about are the ones the command was told to write.
    """
    candidates = [name for name in names or [] if name and not is_plugin_file(name, log_file)]
    ranked: List[str] = []
    for extension in RESULT_PRIORITY:
        # Within one extension, nearest the job directory first: a deeper
        # file is usually a step's scratch copy. Never across extensions, so
        # an .out in a sub-folder still beats an .xyz at the top.
        ranked += sorted(
            (name for name in candidates if name.lower().endswith(extension)),
            key=lambda name: name.replace("\\", "/").count("/"),
        )
    # Deduplicated, keeping the best rank each file reached.
    seen = set()
    ordered = []
    for name in ranked:
        if name not in seen:
            seen.add(name)
            ordered.append(name)
    return ordered


def primary_output(names: Sequence[str], log_file: str = "") -> str:
    """The one file to open, or "" when none of them looks like a result."""
    ranked = likely_outputs(names, log_file)
    return ranked[0] if ranked else ""


#: How deep a fetch pattern may reach. A pattern is allowed to name a
#: sub-directory, but not to turn a download into a walk of a scratch tree.
MAX_FETCH_DEPTH = 4


def list_remote_files(transport: Transport, remote_dir: str, depth: int = 1) -> List[str]:
    """File names inside ``remote_dir``, ``depth`` levels down.

    Depth 1 is the plain listing and stays the default: recursion is a more
    expensive command, and it is only worth it when a fetch pattern names a
    sub-directory.

    Whatever the depth, every name is validated before it is returned. The
    listing comes from the remote machine and is later joined onto a local
    directory to download into, so a name like ``../../.bashrc`` would write
    outside the download folder.
    """
    speaker = dialect.for_host(transport.host)
    if depth > 1:
        result = transport.run(speaker.list_tree(remote_dir, depth))
    else:
        result = transport.run(speaker.list_dir(remote_dir))
    names = []
    for line in (result.stdout or "").splitlines():
        name = line.strip()
        if not name or name.endswith("/"):
            continue
        safe = safe_relative_name(name) if depth > 1 else safe_download_name(name)
        if name.replace("\\", "/") != safe:
            logging.warning("Job Manager: skipping suspicious remote file name %r", name)
            continue
        names.append(safe)
    return names


def safe_download_name(name: str) -> str:
    """The bare file name, or "" if ``name`` is not one."""
    cleaned = (name or "").replace("\\", "/").strip()
    if not cleaned or cleaned in (".", "..") or cleaned.startswith("/"):
        return ""
    if "/" in cleaned or os.path.splitdrive(cleaned)[0]:
        return ""
    return cleaned


def safe_relative_name(name: str) -> str:
    """The same, but allowing sub-directories: ``scratch/mol.out``.

    Every name here comes from the remote machine and is then joined onto a
    local directory to write into, so the rules are the ones that keep it
    inside: nothing absolute, no drive letter, and no ``..`` in any segment.
    The result is always spelled with forward slashes.
    """
    cleaned = (name or "").replace("\\", "/").strip()
    if not cleaned or cleaned.startswith("/") or os.path.splitdrive(cleaned)[0]:
        return ""
    segments = [part for part in cleaned.split("/") if part not in ("", ".")]
    if not segments or any(part == ".." for part in segments):
        return ""
    return "/".join(segments)


def matches_pattern(name: str, pattern: str) -> bool:
    """fnmatch, but a ``*`` stops at a directory boundary.

    ``fnmatch`` alone treats the whole string as one word, so ``*.out`` would
    match ``scratch/mol.out`` the moment the listing went one level deep --
    quietly changing what every existing pattern means. Matching segment by
    segment keeps ``*.out`` meaning "in the job directory", and makes
    ``scratch/*.out`` and ``*/*.out`` say what they look like they say.

    ``**`` stands for any number of directories, as it does everywhere else.
    """
    name_parts = [p for p in (name or "").split("/") if p]
    pattern_parts = [p for p in (pattern or "").split("/") if p]

    def match_from(name_index: int, pattern_index: int) -> bool:
        while pattern_index < len(pattern_parts):
            part = pattern_parts[pattern_index]
            if part == "**":
                # Try consuming nothing, then one segment, then two...
                for skip in range(name_index, len(name_parts) + 1):
                    if match_from(skip, pattern_index + 1):
                        return True
                return False
            if name_index >= len(name_parts):
                return False
            if not fnmatch.fnmatch(name_parts[name_index], part):
                return False
            name_index += 1
            pattern_index += 1
        return name_index == len(name_parts)

    return match_from(0, 0)


def pattern_depth(globs: Sequence[str]) -> int:
    """How deep the listing has to go for these patterns. 1 is no recursion.

    Depth costs a recursive listing on the far end, so it is taken from what
    was actually asked for rather than applied always. ``**`` is capped: a
    pattern that means "anywhere" must not turn a fetch into a walk of a
    scratch directory with a hundred thousand files in it.
    """
    depth = 1
    for pattern in globs or []:
        parts = [p for p in (pattern or "").strip().split("/") if p]
        if any(part == "**" for part in parts):
            return MAX_FETCH_DEPTH
        depth = max(depth, len(parts))
    return min(depth, MAX_FETCH_DEPTH)


def select_files(names: Iterable[str], globs: Sequence[str]) -> List[str]:
    patterns = [g.strip() for g in (globs or []) if g and g.strip()]
    if not patterns:
        return list(names)
    selected = []
    for name in names:
        if any(matches_pattern(name, pattern) for pattern in patterns):
            selected.append(name)
    return selected


def file_digest(path: str) -> str:
    """sha256 of a local file."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def sent_digest(job: Job, input_path: str) -> str:
    """sha256 of an input as it was uploaded; for an older job, as it is now."""
    known = (job.input_digests or {}).get(os.path.basename(input_path))
    return known or file_digest(input_path)


def is_result_copy(path: str, input_path: str) -> bool:
    """Whether ``path`` is where :func:`fetch_beside_input` puts a result that
    has the name of the input ``input_path``."""
    stem, extension = os.path.splitext(os.path.basename(input_path))
    pattern = re.escape(stem) + r"\.result\d*" + re.escape(extension)
    return bool(re.fullmatch(pattern, os.path.basename(path), re.IGNORECASE))


def fetch_beside_input(
    job: Job, target: str, protected: Collection[str], download: Callable[[str], object]
) -> str:
    """Fetch the host's version of an input file; the path that holds it here.

    ``target`` is the user's own input and is never written. A program may
    replace the uploaded copy, as ORCA does with the ``mol.xyz`` it starts an
    optimisation from: that result is saved as ``mol.result.xyz``. When the job
    left the file alone, the input already here is the result.
    """
    parent = os.path.realpath(os.path.dirname(target))
    with tempfile.TemporaryDirectory(prefix=".moleditpy-download-", dir=parent) as staging_dir:
        staging = os.path.join(staging_dir, "result")
        download(staging)
        if file_digest(staging) == sent_digest(job, target):
            return target
        stem, extension = os.path.splitext(os.path.basename(target))
        taken = {os.path.normcase(path) for path in protected}
        number = ""
        while True:
            copy = os.path.join(parent, f"{stem}.result{number}{extension}")
            if os.path.normcase(copy) not in taken:
                break
            number = str(int(number or 1) + 1)
        os.replace(staging, copy)
        return copy


def fetch_results(
    transport: Transport,
    job: Job,
    local_dir: str,
    globs: Optional[Sequence[str]] = None,
    failures: Optional[List[str]] = None,
) -> List[str]:
    """Download everything in the job directory matching the fetch globs.

    A file that cannot be fetched does not stop the others; ``failures``
    collects its name and the reason.
    """
    from .runner import stat_host_path

    patterns = [p for p in (globs if globs is not None else (job.fetch_globs or [])) if p.strip()]

    # Only as deep as the patterns actually reach: recursion is a more
    # expensive command on the far end, and most fetches want one directory.
    depth = pattern_depth(patterns)
    names = select_files(list_remote_files(transport, job.remote_dir, depth), patterns)
    # The wrapper's own log is not a result: it holds whatever the command
    # wrote to stdout and stderr, while the calculation's real output is the
    # file the command was told to write. It used to be forced into every
    # download, and `*.log` in the default patterns fetched it besides -- so a
    # directory of results carried a job.log next to the .out nobody wanted to
    # tell apart. It stays on the host, where Log reads it live.
    #
    # Never automatically: it is this plugin's file rather than the
    # calculation's output, and a results directory should hold only what the
    # job produced. No wildcard reaches it -- not `*.log`, which is there for
    # Gaussian's output, and not an empty pattern list either.
    #
    # Named exactly it is fetched, because that is somebody asking for it: the
    # download chooser lists it and passes back what was ticked.
    if job.log_file and job.log_file not in patterns:
        names = [name for name in names if name != job.log_file]
    # The record and the exit-code file come by themselves, under names of
    # their own; see _fetch_paperwork.
    names = [name for name in names if name not in _paperwork(job) or name in patterns]
    os.makedirs(local_dir, exist_ok=True)
    # Results are downloaded next to the input by default, so the job's own
    # inputs are sitting in the target directory -- and a fetch glob of *.xyz
    # against an input named mol.xyz would otherwise write the remote copy back
    # over the user's file. It is the same bytes today, but a truncated
    # download would destroy the original.
    protected = {os.path.realpath(path) for path in (job.input_files or []) if path}
    downloaded: List[str] = []
    for name in names:
        # Belt and braces: the listing is already filtered, but this is the
        # line that turns a remote string into a local path to write.
        safe = safe_relative_name(name)
        if not safe:
            continue
        target = os.path.join(local_dir, *safe.split("/"))
        # And the check that actually holds: whatever the name looked like, the
        # file has to land inside the directory we were asked to write into.
        root = os.path.realpath(local_dir)
        if not _inside_directory(root, os.path.realpath(os.path.dirname(target))):
            logging.warning("Job Manager: refusing to write outside %s: %r", local_dir, name)
            continue
        parent = os.path.dirname(target)
        if parent and not os.path.isdir(parent):
            os.makedirs(parent, exist_ok=True)
        if os.path.realpath(target) in protected:
            remote = remote_paths.join(job.remote_dir, name)
            try:
                on_host = stat_host_path(transport, transport.host, remote).get("sha256")
                if on_host and on_host == sent_digest(job, target):
                    downloaded.append(target)
                    continue
                downloaded.append(
                    fetch_beside_input(
                        job,
                        target,
                        protected,
                        lambda path, remote=remote: transport.download(remote, path),
                    )
                )
            except (TransportError, OSError) as exc:
                logging.warning("Job Manager: could not download %s", name, exc_info=True)
                _note_failure(failures, name, exc)
            continue
        # Into a part file, then renamed. Results land in the directory the
        # user is working in, so a transfer cut off half way would otherwise
        # leave a truncated .out sitting there under its real name, looking
        # exactly like a complete one -- and over the top of the previous
        # attempt's good copy.
        try:
            _download_atomic(transport, remote_paths.join(job.remote_dir, name), target, local_dir)
        except (TransportError, OSError) as exc:
            logging.warning("Job Manager: could not download %s", name, exc_info=True)
            _note_failure(failures, name, exc)
            continue
        downloaded.append(target)
    _fetch_paperwork(transport, job, local_dir)
    return downloaded


def _note_failure(failures: Optional[List[str]], name: str, exc: Exception) -> None:
    if failures is not None:
        failures.append(f"{name} ({str(exc).strip()[:200] or 'the transfer failed'})")


#: Whose file a local path holds now, for :func:`local_copy_state`.
LOCAL_OWN = "own"
LOCAL_CHANGED = "changed"
LOCAL_OTHER = "other"

#: Network and FAT folders round a file's time, so it is not compared exactly.
_STAMP_TOLERANCE_NS = 2 * 10**9


def local_key(path: str) -> str:
    """One spelling per local file, for comparing and looking up paths."""
    return os.path.normcase(os.path.normpath(path))


def file_stamp(path: str) -> Optional[List[int]]:
    """``[size, mtime in ns]`` of a local file, or None when it is not there."""
    try:
        found = os.stat(path)
    except OSError:
        return None
    return [found.st_size, found.st_mtime_ns]


def _saved_stamp(job: Job, key: str) -> Optional[List[int]]:
    stamp = (job.download_stamps or {}).get(key)
    if isinstance(stamp, list) and len(stamp) == 2 and all(isinstance(v, int) for v in stamp):
        return stamp
    return None


def _same_file(stamp: Optional[List[int]], now: Optional[List[int]]) -> bool:
    return bool(
        stamp and now and stamp[0] == now[0] and abs(stamp[1] - now[1]) <= _STAMP_TOLERANCE_NS
    )


def downloads_of_others(job: Job, jobs: Iterable[Job]) -> Dict[str, List[Job]]:
    """The jobs other than ``job`` that downloaded each local path.

    A path that is the other job's own input was only counted as downloaded,
    never written (see :func:`fetch_beside_input`), so it is not one of these.
    """
    claims: Dict[str, List[Job]] = {}
    for other in jobs:
        if other.id == job.id:
            continue
        inputs = {local_key(path) for path in other.input_files or [] if path}
        for path in other.downloaded_files or []:
            if path and local_key(path) not in inputs:
                claims.setdefault(local_key(path), []).append(other)
    return claims


def local_copy_state(job: Job, path: str, claims: Dict[str, List[Job]]) -> str:
    """Whether ``path`` still holds what ``job`` downloaded there.

    :data:`LOCAL_OTHER` when another job's download replaced it, and
    :data:`LOCAL_CHANGED` when it is not the file that was written and no job
    in the list accounts for it. A download from before stamps were kept has
    only the order in which the jobs ended to go by.
    """
    key = local_key(path)
    if any(local_key(own) == key for own in job.input_files or [] if own):
        return LOCAL_OWN
    now = file_stamp(path)
    mine = _saved_stamp(job, key)
    if mine is not None and mine == now:
        return LOCAL_OWN
    # Before the tolerant comparison: two jobs that end together write the
    # same .xyz name, at the same size, within a second of each other.
    for other in claims.get(key, ()):
        theirs = _saved_stamp(other, key)
        if _same_remote_file(job, other):
            if _same_file(theirs, now):
                return LOCAL_OWN
            continue
        if theirs is not None:
            replaced = (
                mine is None
                or theirs[1] > mine[1]
                or (_same_file(theirs, now) and not _same_file(mine, now))
            )
        elif mine is not None:
            replaced = False
        else:
            fetched = any(local_key(own) == key for own in job.downloaded_files or [] if own)
            replaced = not fetched or _ended(other) > _ended(job)
        if replaced:
            return LOCAL_OTHER
    return LOCAL_OWN if mine is None or _same_file(mine, now) else LOCAL_CHANGED


def _same_remote_file(job: Job, other: Job) -> bool:
    """Whether two jobs ran in one directory on the host, which the user
    prepared: a file there is the same one for both, whoever fetched it."""
    return bool(
        job.remote_dir and job.host_id == other.host_id and job.remote_dir == other.remote_dir
    )


def _ended(job: Job) -> float:
    return job.finished_at or job.submitted_at


def _paperwork(job: Job) -> tuple:
    """The job record and the exit-code file, as the host names them."""
    from .job_metadata import metadata_name_for
    from .runner import sentinel_for

    return (metadata_name_for(job), sentinel_for(job))


def _fetch_paperwork(transport: Transport, job: Job, local_dir: str) -> None:
    """Bring the job record and the sentinel along with every download.

    Whatever the fetch patterns say: they are what lets a results folder be
    turned back into a job list later, by someone who no longer has this one.
    Neither is a result, so neither is counted as one; a host that has no
    record (a job from before records existed) is not an error.
    """
    from .job_metadata import local_name_for

    for name in _paperwork(job):
        try:
            _download_atomic(
                transport,
                remote_paths.join(job.remote_dir, name),
                os.path.join(local_dir, local_name_for(job, name)),
                local_dir,
            )
        except (TransportError, OSError):
            logging.debug("Job Manager: no %s to bring along for %s", name, job.name)


def _inside_directory(root: str, path: str) -> bool:
    from .local_paths import is_within

    return is_within(path, root)


def _download_atomic(
    transport: Transport, remote: str, target: str, root: str, *, overwrite: bool = True
) -> None:
    """Stage in a private directory; never open a predictable existing link."""
    parent = os.path.realpath(os.path.dirname(target))
    base = os.path.realpath(root)
    if not _inside_directory(base, parent):
        raise TransportError("Download destination escapes the selected directory")
    destination = os.path.join(parent, os.path.basename(target))
    with tempfile.TemporaryDirectory(prefix=".moleditpy-download-", dir=parent) as staging_dir:
        staging = os.path.join(staging_dir, "result")
        transport.download(remote, staging)
        if overwrite:
            os.replace(staging, destination)
        else:
            # Publish exclusively: a file created during transfer must survive.
            os.link(staging, destination)


def _discard(path: str) -> None:
    """Remove a part file, if it got as far as existing."""
    try:
        os.unlink(path)
    except OSError:
        logging.debug("Job Manager: part file not removed: %s", path)
