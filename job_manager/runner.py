"""Blocking job operations: submit, poll, fetch, cancel, tail.

Everything here takes a :class:`~job_manager.transport.base.Transport` and runs
synchronously, so it must be called from a worker thread. Keeping it free of Qt
is what lets the whole workflow be tested against a fake transport with no
event loop and no network.
"""

from __future__ import annotations

import logging
import os
import re
import tempfile
import time
from typing import Dict, List, Optional, Sequence

from . import PLUGIN_VERSION, dialect, job_metadata, remote_paths, remote_runner
from .input_names import (
    UNSAFE_IN_COMMAND as UNSAFE_IN_COMMAND,
)
from .input_names import (
    check_input_name as check_input_name,
)
from .input_names import (
    check_upload_names,
)
from .input_names import (
    command_unsafe_character as command_unsafe_character,
)
from .models import (
    BACKEND_LOCAL,
    SCHEDULER_SHELL,
    SCHEDULER_WINDOWS,
    SENTINEL_NAME,
    STARTED_NAME,
    STATE_CANCELLED,
    STATE_DONE,
    STATE_FAILED,
    STATE_LOST,
    STATE_PENDING,
    STATE_HELD,
    STATE_RUNNING,
    STATE_SUBMITTED,
    HostProfile,
    Job,
    SubmitPreset,
    sanitize_name,
)
from .result_files import (
    MAX_FETCH_DEPTH as MAX_FETCH_DEPTH,
)
from .result_files import (
    PARTIAL_SUFFIX as PARTIAL_SUFFIX,
)
from .result_files import (
    RESULT_PRIORITY as RESULT_PRIORITY,
)
from .result_files import (
    _discard as _discard,
)
from .result_files import (
    _download_atomic as _download_atomic,
)
from .result_files import (
    _inside_directory as _inside_directory,
)
from .result_files import (
    fetch_results as fetch_results,
)
from .result_files import (
    is_plugin_file as is_plugin_file,
)
from .result_files import (
    likely_outputs as likely_outputs,
)
from .result_files import (
    list_remote_files as list_remote_files,
)
from .result_files import (
    matches_pattern as matches_pattern,
)
from .result_files import (
    pattern_depth as pattern_depth,
)
from .result_files import (
    primary_output as primary_output,
)
from .result_files import (
    safe_download_name as safe_download_name,
)
from .result_files import (
    safe_relative_name as safe_relative_name,
)
from .result_files import (
    select_files as select_files,
)
from .schedulers import (
    STATE_UNKNOWN,
    format_command,
    get_scheduler,
    requested_cores,
    requested_memory_mb,
    submit_arguments,
)
from .transport.base import Transport, TransportError

DEFAULT_LOG_NAME = "job.log"
#: Marks the boundaries of a sentinel sweep so one command covers many jobs.
_SENTINEL_MARK = "@@MOLEDITPY@@"

#: The longest command line a sweep sends at once. cmd.exe, the default shell
#: of OpenSSH on Windows, stops at 8191 characters, and a Windows command goes
#: out as base64 UTF-16 at nearly three times its length; elsewhere Linux caps
#: one argument -- the whole of an ssh command -- at 128 KiB.
_WINDOWS_COMMAND_LIMIT = 7000
_POSIX_COMMAND_LIMIT = 100_000


def _read_many(
    transport: Transport,
    paths: Sequence[str],
    mark: str,
    what: str = "",
    host: Optional[HostProfile] = None,
) -> List[Optional[str]]:
    """Every file in ``paths``, in as few commands as fit on one command line.

    One entry per path, in order: what was printed for it between the marks,
    or None when the output stopped short of it. A sweep of every finished
    job in one command failed outright on a Windows host once some ten jobs
    had ended together -- and kept failing, since the same jobs were read
    again on every poll. ``what`` names the operation for a command that fails;
    without it a failure is not an error and its output is read as it is.
    """
    host = host or transport.host
    speak = dialect.for_host(host)
    limit = (
        _WINDOWS_COMMAND_LIMIT if dialect.wrap_remote(host, "x") != "x" else _POSIX_COMMAND_LIMIT
    )
    batches: List[List[str]] = []
    for path in paths:
        if (
            batches
            and len(dialect.wrap_remote(host, speak.read_files(batches[-1] + [path], mark)))
            <= limit
        ):
            batches[-1].append(path)
        else:
            batches.append([path])
    contents: List[Optional[str]] = []
    for batch in batches:
        result = transport.run(speak.read_files(batch, mark))
        if what:
            result.check(what)
        chunks: List[Optional[str]] = list((result.stdout or "").split(mark)[1:])
        contents += (chunks + [None] * len(batch))[: len(batch)]
    return contents


def effective_root(host: HostProfile) -> str:
    """The remote root to actually build paths from.

    For every real remote host this is just ``host.remote_root``. For a local
    host it is resolved to an absolute path first: a leading ``~`` there would
    otherwise be expanded twice, by two resolvers not guaranteed to agree --
    bash's own ``$HOME`` for every command ``LocalTransport.run()`` sends, and
    Python's ``os.path.expanduser()`` for every file ``upload()``/``download()``
    moves. Where they differ -- ``$HOME`` set explicitly, a profile that
    redirects it, anything short of the ordinary case -- ``mkdir`` and upload
    land in one directory while ``cd`` and ``chmod`` look in another that
    happens to exist, and submission fails on every job with "No such file or
    directory" for a script that really is on disk, just not where the shell
    was told to look for it. Resolving it once, here, with the same call the
    transport itself uses, means both sides are always given the identical
    absolute path.
    """
    root = host.remote_root or "~/moleditpy_jobs"
    if host.backend == BACKEND_LOCAL:
        root = host.local_root() or os.path.abspath(os.path.expanduser(root))
        # Forward slashes throughout: the path is about to be embedded in
        # shell commands built by posixpath, and a mix of separators is one
        # more way for the shell's idea of the path and the file that is
        # actually there to quietly stop being the same string.
        root = root.replace("\\", "/")
    return root


def make_remote_dir(
    host: HostProfile, job_name: str, when: Optional[float] = None, job_id: str = ""
) -> str:
    """Where one job's files live on the host: ``<root>/<stamp>_<name>_<id>``.

    The job id is in the name because the stamp is only accurate to the second,
    and two jobs of the same name submitted within one second -- a batch, a
    loop, two clicks -- landed in *one* directory. They then overwrote each
    other's wrapper and inputs and, worse, shared a single ``.moleditpy_rc``:
    whichever finished first decided what both jobs were reported to have done.

    The timestamp stays in front so the directory listing is still in the order
    the jobs were submitted, which is what makes it readable by hand.
    """
    stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(when or time.time()))
    name = f"{stamp}_{sanitize_name(job_name)}"
    if job_id:
        name = f"{name}_{sanitize_name(job_id, fallback='')}"
    return remote_paths.join(effective_root(host), name)


def input_name_for(job: Job, local_files: Sequence[str]) -> str:
    """What ``{input}`` means for this job.

    A name the user gave for a file already on the host wins over an uploaded
    one: it is the explicit answer, and the whole point of naming it. Empty is
    allowed -- a command-only job has no input file at all, and the templates
    that do not mention one run perfectly well without.
    """
    check_upload_names(local_files, windows=job.scheduler == SCHEDULER_WINDOWS)
    name = (
        safe_relative_name(job.remote_input)
        if job.remote_input
        else (os.path.basename(local_files[0]) if local_files else "")
    )
    check_input_name(name)
    return name


def _default_log_name(job: Job, local_files: Sequence[str]) -> str:
    """``job.log``, unless the input's own output would have that name.

    Gaussian writes ``job.log`` for ``job.gjf``. Both went into one file, and
    a download leaves the wrapper's log on the host.
    """
    names = [os.path.basename(path) for path in local_files] + [job.remote_input or ""]
    stems = {os.path.splitext(remote_paths.basename(name))[0].casefold() for name in names}
    return DEFAULT_LOG_NAME if "job" not in stems else "moleditpy_wrapper.log"


def name_job_files(job: Job, scheduler, local_files: Sequence[str] = ()) -> None:
    """Decide what the wrapper writes, and under what names.

    In a directory this plugin made for the job, the shared defaults are
    fine: nothing else is in there. In one the *user* prepared they are not.
    That directory holds their files, and very likely other jobs submitted
    into it -- and two jobs sharing one ``.moleditpy_rc`` means whichever
    finishes first decides what both are reported to have done. So everything
    written there carries the job id.
    """
    if not job.remote_dir_provided:
        job.log_file = safe_relative_name(job.log_file) or _default_log_name(job, local_files)
        job.script_name = safe_relative_name(job.script_name)
        job.sentinel_name = safe_relative_name(job.sentinel_name)
        return
    tag = sanitize_name(job.id, fallback="job")
    stem, extension = os.path.splitext(scheduler.script_name)
    job.script_name = safe_relative_name(job.script_name) or f"{stem}_{tag}{extension}"
    job.log_file = safe_relative_name(job.log_file) or f"moleditpy_{tag}.log"
    job.sentinel_name = safe_relative_name(job.sentinel_name) or f"{SENTINEL_NAME}_{tag}"


def sentinel_for(job: Job) -> str:
    """The completion file this job writes; the shared name for older jobs."""
    return safe_relative_name(job.sentinel_name) or SENTINEL_NAME


def script_name_for(job: Job, scheduler) -> str:
    return safe_relative_name(job.script_name) or scheduler.script_name


def check_job_file_conflicts(job: Job, scheduler, local_files, relay_filenames=()) -> None:
    reserved = {
        script_name_for(job, scheduler),
        job.log_file,
        job.log_file + ".err",
        sentinel_for(job),
        sentinel_for(job) + ".tmp",
        STARTED_NAME,
        job_metadata.metadata_name_for(job),
    }
    inputs = {os.path.basename(path) for path in local_files}
    inputs.update(relay_filenames)
    if job.remote_input:
        inputs.add(safe_relative_name(job.remote_input))
    if job.scheduler == SCHEDULER_WINDOWS:
        reserved = {name.casefold() for name in reserved}
        inputs = {name.casefold() for name in inputs}
    conflicts = sorted(inputs & reserved)
    if conflicts:
        raise ValueError(
            "Input filenames conflict with reserved job wrapper files: "
            + ", ".join(conflicts)
            + ". Rename these inputs before submitting."
        )


def require_remote_path(
    transport: Transport, host: HostProfile, path: str, directory: bool = False
) -> None:
    """Fail before submitting if a path the user typed is not on the host.

    Only for paths they typed. ``mkdir -p`` would otherwise make the typo,
    and the job would run in a new empty directory with none of the files it
    was prepared with -- reported as a clean failure of the calculation
    rather than as the mistake it is.
    """
    result = transport.run(dialect.for_host(host).exists(path, directory=directory))
    if dialect.PRESENT not in (result.stdout or ""):
        what = "directory" if directory else "file"
        raise TransportError(f"No such {what} on {host.name}: {path}")


def prepare_remote_dir(transport: Transport, host: HostProfile, job: Job) -> None:
    """Make the job's directory, or check the one the user named is there."""
    if job.remote_dir_provided and job.remote_dir:
        require_remote_path(transport, host, job.remote_dir, directory=True)
        if job.remote_input:
            safe_input = safe_relative_name(job.remote_input)
            if not safe_input:
                raise ValueError(
                    "Remote input must be a relative file name inside the remote directory"
                )
            job.remote_input = safe_input
            require_remote_path(transport, host, remote_paths.join(job.remote_dir, safe_input))
        return
    job.remote_dir = job.remote_dir or make_remote_dir(host, job.name, job_id=job.id)
    transport.mkdirs(job.remote_dir)


def submit_job(
    transport: Transport,
    host: HostProfile,
    preset: SubmitPreset,
    job: Job,
    local_files: Sequence[str],
    run_after: str = "",
    start_after: float = 0.0,
    run_after_any: bool = False,
    relay_source_dir: str = "",
    relay_filenames: Sequence[str] = (),
) -> Job:
    """Create the remote directory, upload everything, enqueue the script.

    ``run_after`` chains this job behind another process on the same
    machine: the wrapper waits for it before running anything. Only the
    no-queue scheduler uses it -- a real queue does its own serialising.
    ``run_after_any`` asks for a dependency the predecessor satisfies by
    ending rather than by succeeding.

    Input files are optional: a job may instead run a command over work the
    user has already staged on the host (``job.remote_dir_provided``).

    ``relay_source_dir``/``relay_filenames`` copy files from a previous job's
    own directory into this one's -- written *into the generated script*
    itself, not run ahead of submission, which is what lets this relay from a
    job that has not finished yet: whatever gates this job's start (a queue
    dependency, or the wrapper's own wait for a pid) already guarantees the
    predecessor is done by the time those lines run.
    """
    scheduler = get_scheduler(host.scheduler)
    if not (preset.command_template or "").strip():
        raise ValueError("No command to run")

    name_job_files(job, scheduler, local_files)
    # Before the directory is made and anything is uploaded: a name that cannot
    # go into the command line is not a job, and leaving its files on the host
    # would be litter nobody goes back for.
    input_name = input_name_for(job, local_files)
    check_job_file_conflicts(job, scheduler, local_files, relay_filenames)
    # Before anything reaches the host, for the same reason: an unbalanced
    # quote in the options is a typo to report, not a directory to litter.
    # Only where there is a queue to hand them to -- the built-in modes ignore
    # them, so a typo there must not stop a submission that never uses them.
    options = (host.submit_options, preset.submit_options) if scheduler.queue_directives else ()
    try:
        submit_arguments(*options)
    except ValueError as exc:
        raise ValueError(f"Submit options could not be read: {exc}") from None
    schedule_options = {}
    scheduled_start = start_after or job.start_after
    if scheduler.start_time_prefix and scheduled_start > 0:
        # qsub parses its -a date in the submission host's timezone. Format
        # the requested epoch there (not on the GUI machine), including DST
        # at the target date. No timezone override leaks into -V job exports.
        target = int(scheduled_start)
        result = transport.run(
            f"date -d @{target} +%Y%m%d%H%M.%S 2>/dev/null || date -r {target} +%Y%m%d%H%M.%S"
        )
        output = result.stdout.strip().splitlines()
        stamp = output[-1].strip() if output else ""
        if not result.ok or not re.fullmatch(r"[0-9]{12}\.[0-9]{2}", stamp):
            raise TransportError(
                "Could not format the scheduled start time on the submission host: "
                + (result.stderr or result.stdout).strip()[:300]
            )
        schedule_options["start_time_text"] = stamp
    prepare_remote_dir(transport, host, job)
    # After the directory is decided, so {jobdir} has something to say.
    extra_args = submit_arguments(
        *options,
        substitute=lambda word: format_command(
            word,
            input_name,
            preset,
            sanitize_name(job.name),
            job.remote_dir,
            [os.path.basename(path) for path in local_files],
        ),
    )

    for path in local_files:
        transport.upload(path, remote_paths.join(job.remote_dir, os.path.basename(path)))

    relay_lines = (
        dialect.for_host(host).relay_lines(relay_source_dir, relay_filenames)
        if relay_source_dir and relay_filenames
        else []
    )
    script = scheduler.build_script(
        sanitize_name(job.name),
        preset,
        input_name,
        job.log_file,
        run_after=run_after if scheduler.supports_chaining else "",
        start_after=start_after or job.start_after,
        remote_dir=job.remote_dir,
        run_after_any=run_after_any or job.chain_any,
        sentinel=sentinel_for(job),
        preamble=host.environment_commands(),
        relay_lines=relay_lines,
        input_files=[os.path.basename(path) for path in local_files],
        **schedule_options,
    )
    job.command = script
    script_name = script_name_for(job, scheduler)
    script_remote = remote_paths.join(job.remote_dir, script_name)
    _upload_text(transport, script, script_remote)

    submit_cmd = scheduler.submit_command(script_name, job.log_file, extra_args)
    result = transport.run(
        dialect.for_host(host).run_in(job.remote_dir, submit_cmd),
        timeout=max(60, int(host.command_timeout or 60)),
    )
    if not result.ok:
        raise TransportError(
            f"Submission failed (rc={result.rc}): {(result.stderr or result.stdout).strip()[:400]}"
        )

    remote_job_id = scheduler.parse_submit_output(result.stdout, result.stderr)
    if not remote_job_id:
        raise TransportError(
            "Submitted, but the job id could not be read from:\n"
            f"{(result.stdout or result.stderr).strip()[:400]}"
        )

    job.remote_job_id = remote_job_id
    job.submitted_at = time.time()
    job.touch(STATE_SUBMITTED)
    record_submission(transport, host, job)
    return job


def _upload_text(transport: Transport, text: str, remote_path: str) -> None:
    """Upload an in-memory string, forcing LF endings for the remote shell.

    A ``.ps1`` gets a UTF-8 byte order mark: Windows PowerShell 5.1 reads a
    script without one in the system's ANSI code page, so a job directory or
    input name outside ASCII reached the wrapper garbled and the job failed.
    """
    encoding = "utf-8-sig" if remote_path.lower().endswith(".ps1") else "utf-8"
    handle = tempfile.NamedTemporaryFile(
        mode="w", encoding=encoding, newline="\n", suffix=".sh", delete=False
    )
    try:
        with handle:
            handle.write(text)
        transport.upload(handle.name, remote_path)
    finally:
        try:
            os.unlink(handle.name)
        except OSError:
            logging.debug("Job Manager: temp script not removed: %s", handle.name)


#: Separates the record from anything a login script printed before it.
_RECORD_MARK = "@@MOLEDITPY-RECORD@@"


def probe_execution(transport: Transport, host: HostProfile, job: Job) -> Dict[str, str]:
    """What only the host can say: the absolute job directory, the account the
    job runs under and the machine's own name.

    ``~/moleditpy_jobs/...`` and a profile's user name are what this side
    knows; the record must say where the files really are, under whom, on a
    login node whose name may not be the one typed into the profile.
    """
    result = transport.run(dialect.for_host(host).where_am_i(job.remote_dir))
    lines = [line.strip() for line in (result.stdout or "").splitlines() if line.strip()]
    if not result.ok or len(lines) < 3:
        return {}
    # The last three: a login script may print a banner first.
    directory, user, machine = lines[-3:]
    return {"absolute_dir": directory, "run_as": user, "run_on": machine}


def read_job_record(transport: Transport, host: HostProfile, job: Job) -> Optional[dict]:
    """The record in the job's directory, or None if there is none (yet)."""
    if not job.remote_dir:
        return None
    path = remote_paths.join(job.remote_dir, job_metadata.metadata_name_for(job))
    result = transport.run(dialect.for_host(host).read_files([path], _RECORD_MARK))
    chunks = (result.stdout or "").split(_RECORD_MARK)
    return job_metadata.parse(chunks[-1].strip()) if len(chunks) > 1 else None


def write_job_record(
    transport: Transport,
    host: HostProfile,
    job: Job,
    events: Sequence[dict] = (),
    execution: Optional[dict] = None,
) -> dict:
    """Merge ``events`` into the record beside the sentinel and write it back.

    Read first: the record may have been extended from another machine since
    this one last wrote it, and its history must survive. Written to a
    temporary name and renamed, so a rebuild running at the same moment never
    reads half a file.
    """
    previous = read_job_record(transport, host, job)
    record = job_metadata.build_record(
        job,
        host,
        plugin_version=PLUGIN_VERSION,
        execution=execution,
        history=events,
        previous=previous,
    )
    name = job_metadata.metadata_name_for(job)
    final = remote_paths.join(job.remote_dir, name)
    staging = remote_paths.join(job.remote_dir, f"{name}.{os.getpid()}.tmp")
    _upload_text(transport, job_metadata.dumps(record), staging)
    transport.run(dialect.for_host(host).move(staging, final)).check("write the job record")
    return record


def record_submission(transport: Transport, host: HostProfile, job: Job) -> None:
    """Write the first record once the job is in the queue.

    Never fails the submission: the job is already running or waiting, and
    missing paperwork is no reason to report it as not submitted.
    """
    try:
        execution = probe_execution(transport, host, job)
        execution["submitted_at"] = job.submitted_at
        write_job_record(
            transport,
            host,
            job,
            [job_metadata.history_entry("submitted", note=job.note, remote_dir=job.remote_dir)],
            execution,
        )
    except Exception:  # noqa: BLE001 - see the docstring
        logging.warning(
            "Job Manager: could not write the job record for %s", job.name, exc_info=True
        )


def find_job_records(transport: Transport, host: HostProfile, depth: int = 2) -> List[dict]:
    """Every record under the host's job root, read in one round trip.

    ``depth`` 2 is ``<root>/<job directory>/<record>``: where every job this
    plugin made a directory for keeps it. A job run in a directory the user
    chose elsewhere is not under the root and is not found here.
    """
    root = effective_root(host)
    speak = dialect.for_host(host)
    listing = transport.run(speak.find_named(root, depth, job_metadata.METADATA_PREFIX))
    names = [
        safe_relative_name(line.strip())
        for line in (listing.stdout or "").splitlines()
        if line.strip().endswith(".json") and not line.strip().endswith(".tmp")
    ]
    names = [name for name in names if name]
    if not names:
        return []
    records: List[dict] = []
    paths = [remote_paths.join(root, name) for name in names]
    for chunk in _read_many(transport, paths, _RECORD_MARK, host=host):
        record = job_metadata.parse(chunk.strip()) if chunk is not None else None
        if record is not None:
            records.append(record)
    return records


def short_id(job_id: str) -> str:
    """``12345.head.cluster`` -> ``12345``; qstat truncates the suffix."""
    return (job_id or "").split(".")[0].strip()


def _lookup_state(queue_states: Dict[str, str], job_id: str) -> Optional[str]:
    if job_id in queue_states:
        return queue_states[job_id]
    return queue_states.get(short_id(job_id))


def submit_to_runner(
    transport: Transport,
    host: HostProfile,
    preset: SubmitPreset,
    job: Job,
    local_files: Sequence[str],
    after_job: Optional[Job] = None,
    relay_source_dir: str = "",
    relay_filenames: Sequence[str] = (),
    force: bool = False,
) -> Job:
    """Upload a job and put it in the remote runner's queue.

    The wrapper script is exactly the one the no-queue scheduler builds -- same
    sentinel, same signal traps -- so completion is detected the same way it is
    everywhere else. What changes is who starts it: the queue on the host,
    rather than this submission.

    Chaining is handed to the runner as a header on the queued script, not as a
    ``kill -0`` wait in the wrapper. The runner knows whether the predecessor
    *succeeded*, which a wrapper watching a pid cannot.

    ``relay_source_dir``/``relay_filenames``: see :func:`submit_job`.

    ``force`` starts the job once its predecessor ends (immediately if absent), ahead of everything
    waiting and past every limit -- see :func:`remote_runner.force_command`.
    """
    scheduler = get_scheduler(host.scheduler)
    flavour = remote_runner.flavour_for(host)
    if not (preset.command_template or "").strip():
        raise ValueError("No command to run")
    from .models import validate_priority

    job.priority = validate_priority(preset.priority)

    remote_runner.require_entry(remote_runner.entry_name(1, job.id, flavour.ENTRY_SUFFIX))
    if after_job is not None:
        remote_runner.require_entry(remote_runner.entry_name(1, after_job.id, flavour.ENTRY_SUFFIX))
    name_job_files(job, scheduler, local_files)
    # Before anything is uploaded; see submit_job.
    input_name = input_name_for(job, local_files)
    check_job_file_conflicts(job, scheduler, local_files, relay_filenames)
    prepare_remote_dir(transport, host, job)
    for path in local_files:
        transport.upload(path, remote_paths.join(job.remote_dir, os.path.basename(path)))

    relay_lines = (
        dialect.for_host(host).relay_lines(relay_source_dir, relay_filenames)
        if relay_source_dir and relay_filenames
        else []
    )
    script = scheduler.build_script(
        sanitize_name(job.name),
        preset,
        input_name,
        job.log_file,
        start_after=job.start_after,
        remote_dir=job.remote_dir,
        sentinel=sentinel_for(job),
        preamble=host.environment_commands(),
        relay_lines=relay_lines,
        input_files=[os.path.basename(path) for path in local_files],
    )
    job.command = script
    # Not `script_name`: that name belongs to the runner's own script below.
    job_script_name = script_name_for(job, scheduler)
    _upload_text(transport, script, remote_paths.join(job.remote_dir, job_script_name))

    directory = remote_runner.runner_dir(effective_root(host))
    script_name = _prepare_runner(transport, host)

    # Claimed on the host, not worked out from a listing: the number is the
    # dispatch order, and one derived from the queue restarts the moment a user
    # clears done/ -- putting the next job ahead of everything still waiting.
    claimed = transport.run(flavour.claim_sequence_command(directory))
    sequence = remote_runner.parse_sequence(claimed.stdout)
    if not sequence:
        raise TransportError(
            "Could not take a queue number on the host: "
            f"{(claimed.stderr or claimed.stdout).strip()[:300]}"
        )
    entry = remote_runner.entry_name(sequence, job.id, flavour.ENTRY_SUFFIX)
    job_script = flavour.build_job_script(
        job.remote_dir,
        job_script_name,
        job.log_file,
        entry=entry,
        directory=directory,
        job_name=job.name,
        after_job_id=after_job.id if after_job is not None else "",
        require_success=not job.chain_any,
        cores=requested_cores(preset),
        memory_mb=requested_memory_mb(preset),
        priority=job.priority,
        gpus=max(0, int(preset.gpus or 0)),
    )
    # Into tmp/, then moved: the runner must never see a half-uploaded script.
    _upload_text(transport, job_script, remote_paths.join(directory, "tmp", entry))
    result = transport.run(
        flavour.enqueue_command(directory, entry, force=force and after_job is not None)
    )
    if not result.ok:
        raise TransportError(
            f"Could not queue the job (rc={result.rc}): "
            f"{(result.stderr or result.stdout).strip()[:300]}"
        )

    if force and after_job is None:
        # Before the helper is started, so it cannot take the job in its turn
        # first. A helper already up may still win the claim; then the job
        # simply started the ordinary way, which is not worth an error.
        transport.run(flavour.force_command(directory, entry))
    if force:
        job.force_run = True

    job.remote_job_id = entry
    job.submitted_at = time.time()
    # Only now: a runner started before the job was queued could empty the
    # queue and exit before it arrived.
    try:
        _start_runner(transport, host, script_name, "The job was queued")
    except TransportError as exc:
        # It is in the queue, and the next submission starts it. Reported as
        # failed it was submitted again, and then ran twice.
        logging.warning("Job Manager: helper not started for %s", job.name, exc_info=True)
        job.last_error = (
            f"{exc} The job is waiting in the queue and starts with the next submission to "
            "this host; do not submit it again. Cancel it if it should not run."
        )
    job.touch(STATE_SUBMITTED)
    record_submission(transport, host, job)
    return job


def _prepare_runner(transport: Transport, host: HostProfile) -> str:
    """Make the helper's directories, push the limits, and make sure the current
    helper script is on the host. Returns that script's name."""
    flavour = remote_runner.flavour_for(host)
    directory = remote_runner.runner_dir(effective_root(host))
    setup = transport.run(
        flavour.setup_command(
            directory,
            remote_runner.slots_for(host),
            host.runner_cores,
            host.runner_memory_mb,
            remote_runner.gpus_for(host),
        )
    )
    setup.check("prepare helper queue")
    # Named after the plugin's own version, not a content hash: the script is
    # fixed for the life of a release, so this is an equally reliable way to
    # tell whether the host already has the current one, and it is a name a
    # user reading the directory over plain ssh can actually place.
    script_name = flavour.runner_script_name(PLUGIN_VERSION)
    if (setup.stdout or "").strip().splitlines()[-1:] != [PLUGIN_VERSION]:
        # Only when it would differ. The script is the same bytes on every
        # submission to the same host, and re-uploading it was an scp per job.
        # The version this replaces is left where it is, deliberately: a
        # script that ran a job is worth keeping, since the queue is readable
        # over plain ssh precisely so a user can see what ran.
        runner_script = flavour.build_runner_script(directory)
        _upload_text(transport, runner_script, remote_paths.join(directory, script_name))
        transport.run(flavour.store_version_command(directory, PLUGIN_VERSION))
    return script_name


def _start_runner(transport: Transport, host: HostProfile, script_name: str, what: str) -> None:
    """Make sure a helper is up, and say so plainly when one cannot be."""
    flavour = remote_runner.flavour_for(host)
    directory = remote_runner.runner_dir(effective_root(host))
    # The versioned name, not the default: the script is named per version, so
    # starting "the runner" by a fixed name starts a file that is not there.
    started = transport.run(flavour.ensure_runner_command(directory, script_name))
    started.check("start helper queue")
    if "missing" in (started.stdout or ""):
        # The queue would sit there for ever otherwise, with the job showing
        # PENDING and nothing on the host to move it.
        raise TransportError(
            f"{what}, but the helper script {script_name} is not on the host, "
            "so nothing will start it."
        )


def force_in_runner(transport: Transport, host: HostProfile, job: Job) -> bool:
    """Start a job that is waiting in the helper queue, now.

    Returns False when it was no longer waiting -- already started, or
    cancelled -- which is not an error: there is nothing left to force.

    A helper is made sure of afterwards, because something has to reap the
    job when it ends; with none up, its entry would sit in ``running/`` and
    the job would read RUNNING for ever.
    """
    if not job.remote_job_id:
        return False
    flavour = remote_runner.flavour_for(host)
    directory = remote_runner.runner_dir(effective_root(host))
    script_name = _prepare_runner(transport, host)
    result = transport.run(flavour.force_command(directory, job.remote_job_id))
    lines = (result.stdout or "").strip().splitlines()
    if lines[-1:] != [remote_runner.FORCED]:
        if lines[-1:] == [remote_runner.NOT_QUEUED]:
            return False
        raise TransportError(
            f"Could not start the job (rc={result.rc}): "
            f"{(result.stderr or result.stdout).strip()[:300]}"
        )
    _start_runner(transport, host, script_name, "The job was started")
    return True


def set_runner_priority(transport: Transport, host: HostProfile, job: Job, priority: int) -> bool:
    """Change the scheduling priority only while the job is waiting."""
    directory = remote_runner.runner_dir(effective_root(host))
    flavour = remote_runner.flavour_for(host)
    script_name = _prepare_runner(transport, host)
    result = transport.run(flavour.set_priority_command(directory, job.remote_job_id, priority))
    result.check("change queue priority")
    answer = result.stdout.strip().splitlines()[-1:]
    if answer == [remote_runner.NOT_QUEUED]:
        return False
    if answer != ["updated"]:
        raise TransportError("The helper did not confirm the priority change")
    _start_runner(transport, host, script_name, "The queue priority was changed")
    return True


def set_runner_hold(transport: Transport, host: HostProfile, job: Job, held: bool) -> bool:
    directory = remote_runner.runner_dir(effective_root(host))
    flavour = remote_runner.flavour_for(host)
    script_name = _prepare_runner(transport, host)
    result = transport.run(flavour.set_hold_command(directory, job.remote_job_id, held))
    result.check("hold job" if held else "release manual hold")
    answer = result.stdout.strip().splitlines()[-1:]
    if answer == [remote_runner.NOT_QUEUED]:
        return False
    if answer != ["updated"]:
        raise TransportError("The helper did not confirm the hold change")
    if not held:
        _start_runner(transport, host, script_name, "The manual hold was released")
    return True


def runner_queue(transport: Transport, host: HostProfile) -> dict:
    """The helper queue on ``host``: what runs, what waits in what order, the limits."""
    directory = remote_runner.runner_dir(effective_root(host))
    result = transport.run(remote_runner.flavour_for(host).queue_detail_command(directory))
    return remote_runner.parse_queue_detail(result.stdout)


def recheck_job(transport: Transport, host: HostProfile, job: Job) -> dict:
    """Look again at a job reported LOST, and say what the host has for it now.

    LOST means the queue no longer listed the job and its exit-code file was
    not there. Both can be momentary -- a file a networked filesystem has not
    shown this client yet, a queue that answered half a listing -- so a job
    that actually finished could be left reading LOST for good. This asks the
    queue again, reads the exit-code file again, and on a helper queue also
    the exit code the helper recorded itself, which is a second witness kept
    in a different directory.

    Works on a copy: what to do with the answer is the caller's decision.
    Returns ``state`` and ``rc`` (what the job should now read), the raw
    ``sentinel`` and ``runner_status`` contents, and the job directory's
    ``files``.
    """
    probe = Job.from_dict(job.to_dict())
    probe.state = STATE_RUNNING
    probe.rc = None
    on_runner = bool(remote_runner.parse_entry(probe.remote_job_id)[1])
    if on_runner:
        updates = poll_runner(transport, host, [probe])
    else:
        updates = poll_host(transport, host, [probe])
    state = updates.get(probe.id, STATE_RUNNING)

    speak = dialect.for_host(transport.host)
    paths = [remote_paths.join(job.remote_dir, sentinel_for(job))]
    if on_runner:
        directory = remote_runner.runner_dir(effective_root(host))
        paths.append(remote_paths.join(directory, "status", job.remote_job_id))
    result = transport.run(speak.read_files(paths, _SENTINEL_MARK))
    result.check("read helper completion status")
    chunks = [chunk.strip() for chunk in (result.stdout or "").split(_SENTINEL_MARK)[1:]]
    sentinel = chunks[0].splitlines()[0].strip() if chunks and chunks[0] else dialect.MISSING
    runner_status = ""
    if on_runner:
        raw = chunks[1] if len(chunks) > 1 and chunks[1] else dialect.MISSING
        runner_status = raw.splitlines()[0].strip()
        if state == STATE_LOST and runner_status.lstrip("-").isdigit():
            # The wrapper's own file is the better witness and is read first;
            # the helper's record stands in only when that one is not there.
            probe.rc = int(runner_status)
            state = STATE_DONE if probe.rc == 0 else STATE_FAILED

    files: List[str] = []
    if job.remote_dir:
        files = list_remote_files(transport, job.remote_dir)
    return {
        "state": state,
        "rc": probe.rc,
        "sentinel": sentinel,
        "runner_status": runner_status,
        "files": files,
        "last_error": probe.last_error if probe.last_error != job.last_error else "",
    }


def list_host_path(transport: Transport, host: HostProfile, path: str, depth: int = 1) -> List[str]:
    """What is under a directory on the host, anywhere the user can read.

    One level marks sub-directories with a trailing ``/``; deeper lists files
    only, named relative to ``path``. The names are shown, never written to a
    local path, so they are returned as the host spelled them.
    """
    require_remote_path(transport, host, path, directory=True)
    speaker = dialect.for_host(transport.host)
    depth = max(1, min(int(depth or 1), MAX_FETCH_DEPTH))
    if depth > 1:
        result = transport.run(speaker.list_tree(path, depth))
    else:
        result = transport.run(speaker.list_dir(path))
    return [line.strip() for line in (result.stdout or "").splitlines() if line.strip()]


def stat_host_path(transport: Transport, host: HostProfile, path: str, digest: bool = True) -> dict:
    """Whether a path is there, what it is, and for a file its size and sha256."""
    result = transport.run(dialect.for_host(transport.host).stat(path, digest))
    lines = [line.strip() for line in (result.stdout or "").splitlines() if line.strip()]
    kind = lines[0] if lines else dialect.MISSING
    info: dict = {"path": path, "exists": kind in (dialect.FILE, dialect.DIRECTORY)}
    if kind == dialect.DIRECTORY:
        info["type"] = "directory"
    elif kind == dialect.FILE:
        info["type"] = "file"
        info["size"] = int(lines[1]) if len(lines) > 1 and lines[1].isdigit() else None
        if digest:
            found = lines[2].lower() if len(lines) > 2 else ""
            # Absent rather than wrong when no digest tool answered.
            info["sha256"] = (
                found if len(found) == 64 and all(c in "0123456789abcdef" for c in found) else ""
            )
    else:
        info["type"] = ""
    return info


def download_host_paths(
    transport: Transport,
    host: HostProfile,
    paths: Sequence[str],
    local_dir: str,
    overwrite: bool = False,
) -> tuple:
    """Fetch named files from anywhere on the host into ``local_dir``.

    Each lands under its own base name. Returns ``(downloaded, skipped)``,
    where ``skipped`` pairs a remote path with the reason: not a file, a name
    that is not safe to write, two paths sharing a base name, or a local file
    already there and ``overwrite`` not given. A file the user has beside
    their work is not something a fetch should be able to replace silently.
    """
    os.makedirs(local_dir, exist_ok=True)
    downloaded: List[str] = []
    skipped: List[tuple] = []
    taken: set = set()
    for path in paths:
        name = safe_download_name(remote_paths.basename(str(path).rstrip("/\\")))
        if not name:
            skipped.append((path, "not a file name that is safe to write here"))
            continue
        if name in taken:
            skipped.append((path, f"another path in this request is also called {name}"))
            continue
        target = os.path.join(local_dir, name)
        if os.path.exists(target) and not overwrite:
            skipped.append((path, f"{target} already exists"))
            continue
        kind = stat_host_path(transport, host, path, digest=False)
        if kind.get("type") != "file":
            skipped.append(
                (path, "no such file on the host" if not kind["exists"] else "not a file")
            )
            continue
        taken.add(name)
        try:
            _download_atomic(transport, path, target, local_dir, overwrite=overwrite)
        except (TransportError, OSError) as exc:
            skipped.append((path, str(exc) or "the transfer failed"))
            continue
        downloaded.append(target)
    return downloaded, skipped


def poll_runner(transport: Transport, host: HostProfile, jobs: Sequence[Job]) -> Dict[str, str]:
    """Where each job is in the remote queue, in one call.

    A job's directory *is* its state: queue, running, or finished. Anything the
    runner no longer lists has ended, and is resolved by the same sentinel
    sweep every other backend uses -- so the exit code is the wrapper's own,
    not the runner's opinion of it.
    """
    tracked = [job for job in jobs if job.remote_job_id]
    if not tracked:
        return {}

    directory = remote_runner.runner_dir(effective_root(host))
    listing_command = remote_runner.flavour_for(host).list_command(directory)
    result = transport.run(listing_command)
    result.check("query helper queue")
    where = remote_runner.parse_listing(result.stdout)

    updates: Dict[str, str] = {}
    finished: List[Job] = []
    for job in tracked:
        place = where.get(job.id)
        if place == "queue":
            if job.state != STATE_PENDING:
                updates[job.id] = STATE_PENDING
        elif place == "held":
            if job.state != STATE_HELD:
                updates[job.id] = STATE_HELD
        elif place == "running":
            if job.state != STATE_RUNNING:
                updates[job.id] = STATE_RUNNING
        else:
            finished.append(job)

    if finished:
        missing = []
        outcomes = _read_sentinels(transport, finished)
        statuses = _runner_statuses(transport, directory, finished)
        for job, outcome in zip(finished, outcomes):
            status = statuses.get(job.id, "")
            if status == remote_runner.STATUS_BLOCKED:
                # It never ran at all: the runner set it aside because what it
                # was waiting for failed, or was never queued.
                job.last_error = "Queued behind a job that did not succeed; it never started."
                outcome = STATE_FAILED
            elif outcome == STATE_LOST and status.lstrip("-").isdigit():
                # The wrapper's exit-code file is the first witness, and it can
                # be missing from this read while the job did finish: a
                # networked filesystem that has not shown it to this client
                # yet. The helper records the same code in its own directory,
                # and a finished job is not LOST while that one says otherwise.
                job.rc = int(status)
                outcome = STATE_DONE if job.rc == 0 else STATE_FAILED
            if outcome != job.state:
                updates[job.id] = outcome
            if outcome == STATE_LOST:
                missing.append(job)
        if missing:
            # Hold/Release moves entries in both directions. Another client
            # can move one between directory scans; do not retire it as LOST
            # on that single observation. Only unresolved jobs trigger a retry.
            retry = transport.run(listing_command)
            retry.check("recheck missing helper entries")
            locations = remote_runner.parse_listing(retry.stdout)
            states = {"held": STATE_HELD, "queue": STATE_PENDING, "running": STATE_RUNNING}
            for job in missing:
                place = locations.get(job.id)
                if place in states:
                    if states[place] == job.state:
                        updates.pop(job.id, None)
                    else:
                        updates[job.id] = states[place]
                elif place == "done" and where.get(job.id) != "done":
                    # It reached done/ between the two listings, so its
                    # evidence may not have been written when it was read; the
                    # next poll reads it. Seen in done/ both times, a job with
                    # no exit code anywhere is over and LOST: holding it back
                    # every poll left it RUNNING for ever.
                    updates.pop(job.id, None)
    return updates


def _runner_statuses(transport: Transport, directory: str, jobs: Sequence[Job]) -> Dict[str, str]:
    """What the helper wrote in ``status/`` for each job: its exit code, or
    :data:`remote_runner.STATUS_BLOCKED` for one it set aside rather than ran.
    Empty for a job it has written nothing for."""
    paths = [remote_paths.join(directory, "status", job.remote_job_id) for job in jobs]
    chunks = _read_many(transport, paths, _SENTINEL_MARK, "read helper completion status")
    statuses: Dict[str, str] = {}
    for job, chunk in zip(jobs, chunks):
        raw = (chunk or "").strip()
        first = raw.splitlines()[0].strip() if raw.splitlines() else ""
        if first and first != dialect.MISSING:
            statuses[job.id] = first
    return statuses


def queue_paused(transport: Transport, host: HostProfile) -> bool:
    """Whether the host's runner is currently holding its queue."""
    directory = remote_runner.runner_dir(effective_root(host))
    result = transport.run(remote_runner.flavour_for(host).is_paused_command(directory))
    # A runner that has never been set up prints nothing at all, and "no queue
    # yet" is not "the queue is held".
    return (result.stdout or "").strip().splitlines()[-1:] == [remote_runner.PAUSED_NAME]


def set_queue_paused(transport: Transport, host: HostProfile, paused: bool) -> bool:
    """Hold the host's queue, or let it move again. Returns the new state.

    The runner re-reads the flag between jobs, so this reaches a runner that is
    already up without restarting it -- and a runner that has since exited
    leaves the flag behind for the next one to find.
    """
    flavour = remote_runner.flavour_for(host)
    directory = remote_runner.runner_dir(effective_root(host))
    # The flag lives in the runner directory, which need not exist yet: pausing
    # a host before its first submission has to be allowed, or the only way to
    # hold a queue would be to start it first.
    transport.run(flavour.prepare_command(directory))
    result = transport.run(flavour.pause_command(directory, paused))
    if not result.ok:
        raise TransportError(
            f"Could not change the queue (rc={result.rc}): "
            f"{(result.stderr or result.stdout).strip()[:300]}"
        )
    return bool(paused)


def probe_resources(transport: Transport, host: HostProfile) -> tuple:
    """Ask the host what it has: ``(cores, memory_mb, threads, gpus)``, 0 where unknown.

    The same question the helper answers for itself when a budget is left at
    "detect" -- asked out loud, so the user can see the numbers, keep them, or
    set a smaller share of a machine they do not have to themselves.
    """
    result = transport.run(remote_runner.flavour_for(host).probe_command(), timeout=30)
    return (
        *remote_runner.parse_probe(result.stdout),
        remote_runner.parse_probe_gpus(result.stdout),
    )


def apply_queue_limits(transport: Transport, host: HostProfile) -> None:
    """Push this host's job and core limits to a runner that is already up.

    Submitting sends them too, but a limit changed between submissions would
    otherwise not take effect until the next one -- which is exactly when the
    user no longer needs it.
    """
    flavour = remote_runner.flavour_for(host)
    directory = remote_runner.runner_dir(effective_root(host))
    result = transport.run(
        flavour.setup_command(
            directory,
            remote_runner.slots_for(host),
            host.runner_cores,
            host.runner_memory_mb,
            remote_runner.gpus_for(host),
        )
    )

    if not result.ok:
        raise TransportError(
            f"Could not apply queue limits (rc={result.rc}): {result.stderr or result.stdout}"
        )


def has_ended(transport: Transport, job: Job) -> bool:
    """Whether the job's exit-code file is there; the job itself is not changed."""
    if not job.remote_dir:
        return False
    probe = Job.from_dict(job.to_dict())
    return _read_sentinels(transport, [probe])[0] in (STATE_DONE, STATE_FAILED)


def cancel_in_runner(transport: Transport, host: HostProfile, job: Job) -> None:
    """Cancel a job whether it is waiting in the queue or already running.

    Taking a waiting job out of the queue frees its slot at once -- the thing
    chained lanes cannot do, since there the successor is bound to a specific
    predecessor.
    """
    if not job.remote_job_id:
        # Never reached the queue: no entry to move and no pid to kill. Asked
        # for anyway when a submission is cancelled while it is still uploading.
        return
    directory = remote_runner.runner_dir(effective_root(host))
    transport.run(
        remote_runner.flavour_for(host).cancel_command(directory, job.remote_job_id)
    ).check("cancel helper job")


def release_in_runner(transport: Transport, host: HostProfile, job: Job) -> None:
    """Let a queued job start although what it waits for did not succeed.

    Used when the user cancels one job of a chain and keeps the rest: without
    it the helper queue sets every job behind the cancelled one aside, which is
    the whole chain thrown away for one deliberate cancellation.
    """
    if not job.remote_job_id:
        return
    directory = remote_runner.runner_dir(effective_root(host))
    transport.run(
        remote_runner.flavour_for(host).release_command(directory, job.remote_job_id)
    ).check("release helper job dependency")


def poll_host(transport: Transport, host: HostProfile, jobs: Sequence[Job]) -> Dict[str, str]:
    """Resolve the state of every active job on one host.

    Exactly two round trips at most: one queue listing, plus one sentinel sweep
    for the jobs that have left the queue since the last poll.

    Returns a mapping of ``Job.id`` -> new state. Jobs whose state is unchanged
    are omitted.
    """
    scheduler = get_scheduler(host.scheduler)
    tracked = [job for job in jobs if job.remote_job_id]
    if not tracked:
        return {}

    status_cmd = scheduler.status_command(
        host.username or "$USER", [job.remote_job_id for job in tracked]
    )
    result = transport.run(status_cmd)
    # An empty queue makes squeue/qstat exit non-zero on some sites, so a
    # failure that says nothing is treated as "nothing queued", not an error.
    # Only a listing on stdout counts as an answer: a login file may print a
    # banner there, and an unreachable controller then read as an empty queue.
    queue_states = scheduler.parse_status(result.stdout)
    listed = any(state != STATE_UNKNOWN for state in queue_states.values())
    if not result.ok and (result.stderr or "").strip() and not listed:
        lowered = result.stderr.lower()
        if "unknown job" not in lowered and "no unfinished" not in lowered:
            raise TransportError(
                f"Status query failed (rc={result.rc}): {result.stderr.strip()[:300]}"
            )

    # A process id says only that some process has it: after a reboot another
    # one can, so the exit-code file of a listed job is read as well.
    by_pid = host.scheduler in (SCHEDULER_SHELL, SCHEDULER_WINDOWS)
    updates: Dict[str, str] = {}
    unsettled: List[tuple] = []
    for job in tracked:
        state = _lookup_state(queue_states, job.remote_job_id)
        if state is None or (by_pid and job.remote_dir):
            unsettled.append((job, state))
        elif state != STATE_UNKNOWN and state != job.state:
            updates[job.id] = state

    if unsettled:
        outcomes = _read_sentinels(transport, [job for job, _listed in unsettled])
        for (job, listed), outcome in zip(unsettled, outcomes):
            if listed is not None and outcome not in (STATE_DONE, STATE_FAILED):
                outcome = listed
            if outcome != job.state:
                updates[job.id] = outcome
    return updates


def _read_sentinels(transport: Transport, jobs: Sequence[Job]) -> List[str]:
    """One command reads every finished job's exit-code file."""
    paths = [remote_paths.join(job.remote_dir, sentinel_for(job)) for job in jobs]
    chunks = _read_many(transport, paths, _SENTINEL_MARK, "read job completion status")
    return [
        _classify_sentinel(chunk.strip() if chunk is not None else dialect.MISSING, job)
        for job, chunk in zip(jobs, chunks)
    ]


def _classify_sentinel(raw: str, job: Job) -> str:
    token = (raw or "").strip().splitlines()[0].strip() if raw.strip() else dialect.MISSING
    if token == dialect.MISSING:
        # Gone from the queue without the wrapper finishing: killed, evicted, or
        # the directory vanished. Distinguish a user cancel from the rest.
        return STATE_CANCELLED if job.state == STATE_CANCELLED else STATE_LOST
    try:
        code = int(token)
    except ValueError:
        return STATE_LOST
    job.rc = code
    return STATE_DONE if code == 0 else STATE_FAILED


#: What kill and taskkill say about a process that is already gone.
_ALREADY_GONE = re.compile(r"no such process|process \S+ not found", re.IGNORECASE)


def cancel_job(transport: Transport, host: HostProfile, job: Job) -> bool:
    """Cancel a job in its scheduler. False when it had already finished.

    Its exit-code file is read first, and a job that has one is left for the
    poll to report as it ended. The built-in modes know a job only by its pid,
    which the system may since have handed to some other process that a kill
    would then take down.
    """
    scheduler = get_scheduler(host.scheduler)
    if not job.remote_job_id:
        return True
    if has_ended(transport, job):
        return False
    result = transport.run(scheduler.cancel_command(job.remote_job_id))
    if not result.ok:
        detail = (result.stderr or result.stdout).strip()
        # Already gone is a success from the user's point of view.
        lowered = detail.lower()
        if "invalid job id" in lowered or "unknown job" in lowered or _ALREADY_GONE.search(detail):
            # It may have ended by itself since the file was read above.
            return not has_ended(transport, job)
        raise TransportError(f"Cancel failed: {detail[:300]}")
    return True


def tail_log(transport: Transport, job: Job, lines: int = 200) -> str:
    safe_log = safe_relative_name(job.log_file)
    if not job.remote_dir or not safe_log:
        return ""
    path = remote_paths.join(job.remote_dir, safe_log)
    result = transport.run(dialect.for_host(transport.host).tail(path, lines))
    return result.stdout or result.stderr or ""


def tail_remote_file(transport: Transport, job: Job, filename: str, lines: int = 200) -> str:
    safe_name = safe_relative_name(filename)
    if not job.remote_dir or not safe_name:
        return ""
    path = remote_paths.join(job.remote_dir, safe_name)
    result = transport.run(dialect.for_host(transport.host).tail(path, lines))
    return result.stdout or result.stderr or ""


#: Re-exported so callers do not need the models module for the common states.
__all__ = [
    "DEFAULT_LOG_NAME",
    "PARTIAL_SUFFIX",
    "STATE_PENDING",
    "STATE_RUNNING",
    "apply_queue_limits",
    "cancel_job",
    "download_host_paths",
    "effective_root",
    "force_in_runner",
    "has_ended",
    "list_host_path",
    "recheck_job",
    "runner_queue",
    "stat_host_path",
    "fetch_results",
    "input_name_for",
    "is_plugin_file",
    "likely_outputs",
    "primary_output",
    "list_remote_files",
    "make_remote_dir",
    "name_job_files",
    "poll_host",
    "prepare_remote_dir",
    "require_remote_path",
    "script_name_for",
    "sentinel_for",
    "queue_paused",
    "release_in_runner",
    "select_files",
    "set_queue_paused",
    "short_id",
    "submit_job",
    "tail_log",
    "tail_remote_file",
]
