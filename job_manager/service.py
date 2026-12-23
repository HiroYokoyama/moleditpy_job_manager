"""Session-scoped coordinator: store + poller + transports + the round trip.

The service outlives the job window on purpose. Closing the monitor must not
stop tracking, so the plugin module owns one service for the whole application
session and the dialog is only a view onto it.
"""

from __future__ import annotations

import glob
import logging
import os
import time
from typing import Any, Callable, Dict, List, Optional, Sequence

from PySide6.QtCore import QCoreApplication, QObject, QThreadPool, Signal

from . import remote_runner
from .models import (
    ACTIVE_STATES,
    SCHEDULER_WINDOWS,
    STATE_BLOCKED,
    STATE_CANCELLED,
    STATE_DONE,
    STATE_DOWNLOADING,
    STATE_FAILED,
    STATE_LOST,
    STATE_PENDING,
    STATE_HELD,
    STATE_SUBMITTED,
    TERMINAL_STATES,
    HostProfile,
    Job,
    SubmitPreset,
    sanitize_name,
    validate_note,
    validate_priority,
)
from .poller import JobPoller
from .result_files import file_stamp, local_key
from .runner import (
    MAX_FETCH_DEPTH,
    cancel_in_runner,
    cancel_job,
    download_host_paths,
    fetch_results,
    has_ended,
    force_in_runner,
    list_host_path,
    list_remote_files,
    recheck_job,
    release_in_runner,
    require_remote_path,
    runner_queue,
    set_runner_priority,
    set_runner_hold,
    stat_host_path,
    tail_log,
    tail_remote_file,
)
from .store import JobsReload, JobStore
from .submission_workflow import SubmissionWorkflow
from .tasks import run_async, shutdown_pool
from .transport import create_transport


#: The fetch pattern for "Download every output file": the whole job folder,
#: subfolders included (as deep as any pattern may reach). The wrapper's own
#: log stays on the host either way; see fetch_results.
EVERY_OUTPUT = ("**",)
#: What a cancel's work returns for a job that had ended before it arrived.
_ALREADY_FINISHED = "already finished"


def not_waiting(job: Job) -> str:
    """Why a force found nothing to start."""
    return f"{job.name} is no longer waiting in the queue: it has started or been cancelled."


class JobService(QObject):
    """Owns all job state and every network operation."""

    jobs_changed = Signal()
    job_updated = Signal(str)  # job_id
    message = Signal(str)  # human-readable status line
    error = Signal(str)
    #: A finished job's files are on disk and ready to open.
    results_ready = Signal(str, list)  # job_id, local paths
    #: The same, but only for the download that starts by itself when a job
    #: ends. Opening a result follows this one: a download somebody asked for
    #: (File Browser's Open, Download...) is opened by whoever asked, and
    #: answering results_ready as well loaded the file twice.
    auto_results_ready = Signal(str, list)  # job_id, local paths
    download_failed = Signal(str, str)  # job_id, message
    #: A tracked job reached a terminal state while the user was elsewhere.
    job_finished = Signal(str, str)  # job_id, state
    log_ready = Signal(str)  # tail of a remote log
    shutting_down = Signal()

    def __init__(self, store: Optional[JobStore] = None, parent: Optional[QObject] = None) -> None:
        super().__init__(parent if parent is not None else QCoreApplication.instance())
        self._shutting_down = False
        self.submissions = SubmissionWorkflow(self)
        self.store = store or JobStore()
        self.store.prune()
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(3)
        #: host_id -> password, session lifetime only. Never persisted.
        self._passwords: Dict[str, str] = {}
        self._downloads_in_flight: set = set()
        #: The Job Monitor's view choices (state filter, sort), kept here so a
        #: reopened window shows what the closed one did. Session lifetime
        #: only: the service lives as long as the process, so quitting resets.
        self.monitor_view_state: Dict[str, Any] = {}
        #: True while a Job Monitor window is open in this process. Read from
        #: LivenessServer's thread so a MoleditPy taking over a tray process
        #: reopens the monitor only when the user actually had it open.
        self.monitor_open: bool = False
        # Late-bound on purpose: passing the bound method would freeze the
        # factory at construction time and ignore any later override.
        self.poller = JobPoller(self.store, lambda host: self.transport_for(host), parent=self)
        self.poller.job_updated.connect(self._on_job_state_changed)
        self.poller.host_error.connect(self._on_host_error)
        self.poller.start()

    # --- transports ---------------------------------------------------------

    def set_password(self, host_id: str, password: str) -> None:
        """Remember a paramiko password for this session only."""
        if password:
            self._passwords[host_id] = password
        else:
            self._passwords.pop(host_id, None)

    def has_password(self, host_id: str) -> bool:
        return host_id in self._passwords

    def transport_for(self, host: HostProfile):
        if host.is_job_server:
            raise ValueError("Job Server uses the high-level backend, not a shell transport")
        return create_transport(host, password=self._passwords.get(host.id))

    # --- inspection ---------------------------------------------------------

    def list_remote_dir(
        self, host: HostProfile, path: str, on_done, on_error=None, owner=None
    ) -> None:
        """Names in a remote directory, or an error if it is not one.

        For the wizard, when a job is about to be pointed at a directory the
        user typed from memory.
        """

        def work() -> List[str]:
            transport = self.transport_for(host)
            try:
                require_remote_path(transport, host, path, directory=True)
                return list_remote_files(transport, path)
            finally:
                transport.close()

        run_async(
            self.pool, work, on_success=on_done, on_error=on_error or self.error.emit, owner=owner
        )

    # --- submission ---------------------------------------------------------

    def submit(
        self,
        host: HostProfile,
        preset: SubmitPreset,
        name: str,
        local_files: List[str],
        auto_download: Optional[bool] = None,
        after_job: Optional[Job] = None,
        start_after: float = 0.0,
        chain_any: bool = False,
        remote_dir: str = "",
        remote_input: str = "",
        relay_source_dir: str = "",
        relay_filenames: Optional[List[str]] = None,
        upload_files: Optional[List[str]] = None,
        force_run: bool = False,
        force_after_previous: bool = False,
        *,
        download_all: Optional[bool] = None,
        beside_input: Optional[bool] = None,
        download_root: Optional[str] = None,
        note: str = "",
    ) -> Job:
        """Create the job record and start the upload/submit on a worker.

        ``after_job`` chains this one behind another job on the same host;
        ``chain_any`` accepts the predecessor merely ending, not succeeding.
        ``remote_dir``/``remote_input`` run the job in a directory already on
        the host rather than a new one. ``relay_source_dir``/``relay_filenames``
        copy files from a previous job's directory into this one's first.

        ``upload_files``, when given, is what actually goes to the host instead
        of ``local_files`` -- a relay uploads a substituted temp copy, but the
        job still belongs to the file the user chose (so results land beside
        that input, not the scratch copy).

        ``force_run`` starts the job ahead of the helper queue on a host that
        has one. Elsewhere it is only recorded: a host with no queue starts a
        job at once anyway unless it is chained, and choosing not to chain is
        the caller's part.
        """
        return self.submissions.submit(
            host,
            preset,
            name,
            local_files,
            auto_download,
            after_job,
            start_after,
            chain_any,
            remote_dir,
            remote_input,
            relay_source_dir,
            relay_filenames,
            upload_files,
            force_run,
            force_after_previous,
            download_all=download_all,
            beside_input=beside_input,
            download_root=download_root,
            note=note,
        )

    @staticmethod
    def _default_name(local_files: List[str], remote_input: str, remote_dir: str) -> str:
        """A name for a job the user did not name, from whatever it is about."""
        return SubmissionWorkflow._default_name(local_files, remote_input, remote_dir)

    def _chain_pid(
        self, after_job: Optional[Job], timeout: float = 120.0, *, require_success: bool = True
    ) -> str:
        """The predecessor's remote pid, waiting for its submission if needed.

        Called from a worker thread. Missing predecessor ids fail safely
        instead of silently dropping an after-success dependency.
        """
        return self.submissions._chain_pid(after_job, timeout, require_success=require_success)

    def _local_dir_for(self, name: str, local_files: Optional[List[str]] = None) -> str:
        """Where this job's results will land.

        Beside the input by default. Falls back to the download root when
        there's nothing to sit beside, or that directory isn't writable.
        """
        return self.submissions._local_dir_for(name, local_files)

    def _on_submitted(self, job: Job) -> None:
        return self.submissions._on_submitted(job)

    def _on_submit_failed(self, job_id: str, message: str) -> None:
        return self.submissions._on_submit_failed(job_id, message)

    # --- state changes ------------------------------------------------------

    def _on_job_state_changed(self, job_id: str, state: str) -> None:
        self.job_updated.emit(job_id)
        job = self.store.jobs.get(job_id)
        if job is None:
            return
        # Must run before download() starts, which moves the job to DOWNLOADING:
        # with auto-download on, chain_blocker read a job that was no longer
        # FAILED here, and the one chance to warn about a dead chain was lost.
        finished = state in TERMINAL_STATES
        if finished:
            # Only from a poll: a failed submission is caught while the user
            # is still in the wizard, not here.
            self.job_finished.emit(job.id, state)
        if finished and state != STATE_DONE:
            self._warn_stranded(job)
        if finished:
            self.record_event(job, "finished", state=state, rc=job.rc, error=job.last_error)
        self._auto_download_if_due(job)

    def _auto_download_if_due(self, job: Job) -> None:
        if job.state in (STATE_DONE, STATE_FAILED) and job.auto_download and not job.downloaded:
            self.download(job, automatic=True)

    def _warn_stranded(self, job: Job) -> None:
        """Say so when a failure has left the jobs behind it unable to start.

        Under ``afterok`` the queue keeps reporting those as PENDING forever;
        nothing is cancelled automatically, but the user has to be told.
        """
        # The whole chain, recursively: everything after the first blocked job
        # is stranded by the same failure, not just that one job.
        for dependent in self.store.dependents_of(job.id, recursive=True):
            if self.store.chain_blocker(dependent) is not None:
                self.error.emit(
                    f"{dependent.name} was queued behind {job.name}, which "
                    f"{job.state.lower()}: it will never start. Cancel it, or "
                    f"resubmit without chaining."
                )
                self.job_updated.emit(dependent.id)

    def _on_host_error(self, host_id: str, message: str) -> None:
        host = self.store.hosts.get(host_id)
        label = host.name if host else host_id
        self.message.emit(f"{label}: {message}")

    # --- the record in the job's directory ---------------------------------

    def record_event(self, job: Job, event: str, **details) -> None:
        """Add one line to the history kept beside the job's sentinel.

        Off the GUI thread and best effort: the record is a safety copy, and a
        host that cannot be reached right now is no reason to hold up, or fail,
        what the user actually did. A Job Server keeps its own record.
        """
        from .job_metadata import history_entry
        from .runner import write_job_record

        host = self.store.hosts.get(job.host_id)
        if host is None or host.is_job_server or not job.remote_dir or self._shutting_down:
            return
        entry = history_entry(event, **details)
        # A copy: the GUI thread goes on changing the job while this runs.
        job = Job.from_dict(job.to_dict())

        def work() -> None:
            transport = self.transport_for(host)
            try:
                write_job_record(transport, host, job, [entry])
            finally:
                transport.close()

        run_async(
            self.pool,
            work,
            on_success=lambda _result: None,
            on_error=lambda message: logging.info(
                "Job Manager: job record for %s not updated: %s", job.name, message
            ),
        )

    # --- results ------------------------------------------------------------

    def list_remote_results(self, job: Job, on_ok, on_error, owner=None) -> None:
        """What is in the job directory, for the download chooser."""
        host = self.store.hosts.get(job.host_id)
        if host is None:
            on_error(f"Host profile for {job.name} no longer exists")
            return

        def work() -> List[str]:
            if host.is_job_server:
                from .server_backend import backend_for

                return [entry["path"] for entry in backend_for(host).files(job)]
            transport = self.transport_for(host)
            try:
                # As deep as a pattern could ever reach, so the tree shows
                # everything, including directories no pattern covers.
                names = list_remote_files(transport, job.remote_dir, MAX_FETCH_DEPTH)
            finally:
                transport.close()
            # The wrapper's log is listed too, so it can be picked deliberately
            # without editing fetch patterns (it's never matched by one).
            return names

        run_async(self.pool, work, on_success=on_ok, on_error=on_error, owner=owner)

    def download(
        self,
        job: Job,
        into: str = "",
        names: Optional[Sequence[str]] = None,
        automatic: bool = False,
    ) -> bool:
        """Fetch the job's outputs; emits ``results_ready`` when they land.

        ``automatic`` marks the download that follows a job's end on its own;
        it also emits ``auto_results_ready``.

        ``into`` is the folder the user picked; without it, the automatic
        choice applies (beside the input, or the shared download folder).

        Returns whether a download actually started -- False if one is already
        running, so a caller need not wait forever on ``results_ready`` (bug
        once left the Open Result window stuck on "Downloading...").
        """
        host = self.store.hosts.get(job.host_id)
        if host is None:
            self.error.emit(f"Host profile for {job.name} no longer exists")
            return False
        if job.id in self._downloads_in_flight:
            self.message.emit(f"Download already in progress for {job.name}")
            return False
        self._downloads_in_flight.add(job.id)
        source_path = self.store.jobs_path
        previous_state = job.state
        # A download taken while the job runs is a snapshot. Counting it as
        # the job's results made the download at its end skip, and the
        # half-written outputs stayed as if they were final.
        started_active = job.is_active
        local_dir = into or job.local_dir or self._local_dir_for(job.name, job.input_files)
        job.local_dir = local_dir
        if not job.is_active:
            job.touch(STATE_DOWNLOADING)
        self.job_updated.emit(job.id)
        #: Taken as soon as the files are written: by the time this is back on
        #: the GUI thread another job's download may have replaced one.
        stamps: Dict[str, Optional[list]] = {}
        failures: List[str] = []

        def work() -> List[str]:
            paths = fetch()
            for path in paths or []:
                stamps[local_key(path)] = file_stamp(path)
            return paths

        def fetch() -> List[str]:
            if host.is_job_server:
                from .server_backend import backend_for

                patterns = (
                    [glob.escape(name) for name in names]
                    if names
                    else (list(EVERY_OUTPUT) if job.download_all else job.fetch_globs)
                )
                return backend_for(host).fetch(job, local_dir, patterns)
            transport = self.transport_for(host)
            try:
                # An explicit set of names is passed as patterns, escaped so each
                # matches only itself: a file called mol[1].out is otherwise a
                # character class that never matches its own name.
                patterns = (
                    [glob.escape(name) for name in names]
                    if names
                    else (list(EVERY_OUTPUT) if job.download_all else None)
                )
                return fetch_results(
                    transport, job, local_dir, globs=patterns, failures=failures
                )
            finally:
                transport.close()

        def done(paths: List[str]) -> None:
            self._downloads_in_flight.discard(job.id)
            if self.store.jobs_path != source_path or self.store.jobs.get(job.id) is not job:
                self.download_failed.emit(job.id, "The job list changed during download")
                return
            # An individual file fetch must not forget earlier downloads.
            job.downloaded_files = list(
                dict.fromkeys(
                    [p for p in job.downloaded_files or [] if os.path.isfile(p)] + list(paths or [])
                )
            )
            kept = {local_key(path) for path in job.downloaded_files}
            # One that could not be read replaces the stamp of an earlier
            # download too: that one describes a file that is gone.
            job.download_stamps = {
                key: stamp
                for key, stamp in {**(job.download_stamps or {}), **stamps}.items()
                if key in kept and stamp is not None
            }
            job.downloaded = job.downloaded or (
                bool(job.downloaded_files) and not started_active and not failures
            )
            job.touch(previous_state if job.state == STATE_DOWNLOADING else None)
            self.store.save_jobs()
            self.job_updated.emit(job.id)
            self.poller.start()
            self.message.emit(f"Downloaded {len(paths or [])} file(s) for {job.name}")
            if failures:
                shown = "\n".join(failures[:10] + (["..."] if len(failures) > 10 else []))
                self.error.emit(
                    f"{len(failures)} file(s) of {job.name} could not be downloaded:\n{shown}\n"
                    "Download the job again to fetch them."
                )
            self.record_event(
                job,
                "downloaded",
                local_dir=local_dir,
                files=len(paths or []),
                automatic=bool(automatic) or None,
            )
            self.results_ready.emit(job.id, list(paths or []))
            if automatic:
                self.auto_results_ready.emit(job.id, list(paths or []))
            if started_active:
                # The job may have ended while this ran, when its own
                # download was refused as already in progress.
                self._auto_download_if_due(job)

        def failed(message: str) -> None:
            self._downloads_in_flight.discard(job.id)
            if self.store.jobs_path != source_path or self.store.jobs.get(job.id) is not job:
                self.download_failed.emit(job.id, "The job list changed during download")
                return
            job.last_error = message
            job.touch(previous_state if job.state == STATE_DOWNLOADING else None)
            self.store.save_jobs()
            self.job_updated.emit(job.id)
            self.poller.start()
            self.download_failed.emit(job.id, message)
            self.error.emit(f"Download failed: {message}")
            if started_active:
                self._auto_download_if_due(job)

        run_async(self.pool, work, on_success=done, on_error=failed)
        return True

    def download_in_flight(self, job_id: str) -> bool:
        """Whether a download for this job has started and not yet ended."""
        return job_id in self._downloads_in_flight

    def fetch_file_to_cache(self, job: Job, filename: str, on_ok, on_error, owner=None) -> None:
        """Fetch one remote file into this job's cache directory."""
        host = self.store.hosts.get(job.host_id)
        if host is None:
            on_error(f"Host profile for {job.name} no longer exists")
            return

        cache_dir = self.store.cache_dir(job.id, create=True)

        def work() -> str:
            from .runner import safe_relative_name

            safe_name = safe_relative_name(filename)
            if not safe_name:
                raise ValueError(f"Unsafe remote filename: {filename}")
            if host.is_job_server:
                from .server_backend import backend_for

                target = os.path.join(cache_dir, *safe_name.split("/"))
                return str(backend_for(host).fetch_file(job, safe_name, target))
            transport = self.transport_for(host)
            try:
                paths = fetch_results(transport, job, cache_dir, globs=[glob.escape(safe_name)])
                if paths and os.path.isfile(paths[0]):
                    return paths[0]
                raise FileNotFoundError(
                    f"Remote file '{filename}' was not found or could not be downloaded"
                )
            finally:
                transport.close()

        run_async(self.pool, work, on_success=on_ok, on_error=on_error, owner=owner)

    def cancel(self, job: Job, release_dependents: bool = True) -> None:
        """Cancel one job, releasing helper-queue dependents when requested.

        Cancelling the middle job used to take the rest of the chain with it,
        since a cancelled job leaves no exit code for the helper queue to
        check. Helper dependents are released on the host, so it holds even
        with MoleditPy closed, unless the caller says otherwise. Native queue
        dependencies remain under that scheduler's control.
        """
        host = self.store.hosts.get(job.host_id)
        if host is None:
            self.error.emit(f"Host profile for {job.name} no longer exists")
            return
        if not job.is_active:
            # Nothing on the host to cancel yet (UPLOADING), or already over.
            # Marking an uploading job CANCELLED here was undone the moment its
            # submission finished and put it in the queue after all.
            self.error.emit(f"{job.name} is {job.state} and cannot be cancelled now")
            return
        dependents = (
            self.store.dependents_of(job.id)
            if release_dependents and host.uses_remote_runner
            else []
        )

        def work() -> object:
            if host.is_job_server:
                from .server_backend import backend_for

                return backend_for(host).cancel(job)
            transport = self.transport_for(host)
            try:
                if host.uses_remote_runner:
                    # Before anything is released: what waits for a job that
                    # failed by itself must not start.
                    if has_ended(transport, job):
                        return _ALREADY_FINISHED
                    # Released before the cancel: a helper pass landing between
                    # the two saw a predecessor that ended without exit code 0
                    # and set the dependents aside for good.
                    for dependent in dependents:
                        release_in_runner(transport, host, dependent)
                    cancel_in_runner(transport, host, job)
                elif not cancel_job(transport, host, job):
                    return _ALREADY_FINISHED
            finally:
                transport.close()

        def done(_result) -> None:
            if self.store.jobs.get(job.id) is not job:
                return
            if _result is _ALREADY_FINISHED:
                # Left to the poll, which reports how it ended and downloads.
                self.message.emit(f"{job.name} had already finished; nothing was cancelled")
                self.poller.prime(host.id)
                return
            for dependent in dependents:
                if self.store.jobs.get(dependent.id) is dependent:
                    dependent.chain_any = True
                    dependent.touch()
            if host.is_job_server:
                # One that ended by itself is left to the poll, like above:
                # taken from this answer it was never downloaded.
                if _result["state"] in (STATE_DONE, STATE_FAILED):
                    self.message.emit(f"{job.name} had already finished; nothing was cancelled")
                    self.poller.prime(host.id)
                    return
                job.touch(_result["state"])
                self.store.save_jobs()
                self.job_updated.emit(job.id)
                self.poller.prime(host.id)
                return
            job.touch(STATE_CANCELLED)
            self.store.save_jobs()
            self.job_updated.emit(job.id)
            self.message.emit(f"Cancelled {job.name}")
            self.record_event(job, "cancelled")

        run_async(self.pool, work, on_success=done, on_error=self.error.emit)

    def tail(self, job: Job, lines: int = 200) -> None:
        """Asynchronously read the tail of the remote log; result via message."""
        host = self.store.hosts.get(job.host_id)
        if host is None:
            self.error.emit("Host profile no longer exists")
            return

        def work() -> str:
            if host.is_job_server:
                from .server_backend import backend_for

                return backend_for(host).tail(job, lines)
            transport = self.transport_for(host)
            try:
                return tail_log(transport, job, lines)
            finally:
                transport.close()

        run_async(self.pool, work, on_success=self.log_ready.emit, on_error=self.error.emit)

    def tail_file(
        self,
        job: Job,
        filename: str,
        lines: int = 200,
        on_done: Optional[Callable[[str], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
        owner=None,
    ) -> None:
        """Asynchronously read the tail of any remote file in the job's directory."""
        host = self.store.hosts.get(job.host_id)
        if host is None:
            err = "Host profile no longer exists"
            (on_error or self.error.emit)(err)
            return

        def work() -> str:
            if host.is_job_server:
                from .server_backend import backend_for

                return backend_for(host).tail_file(job, filename, lines)
            transport = self.transport_for(host)
            try:
                return tail_remote_file(transport, job, filename, lines)
            finally:
                transport.close()

        success_handler = on_done or self.log_ready.emit
        error_handler = on_error or self.error.emit
        run_async(self.pool, work, on_success=success_handler, on_error=error_handler, owner=owner)

    # --- jumping the queue, and looking again ---------------------------------

    def force_refusal(self, job: Job) -> str:
        """Why ``job`` cannot be forced to start now, or "" when it can."""
        host = self.store.hosts.get(job.host_id)
        if host is None:
            return f"Host profile for {job.name} no longer exists"
        if host.is_job_server:
            if job.state == STATE_HELD:
                return f"{job.name} is held: release it first; a hold outranks force run."
        elif not host.uses_remote_runner or not remote_runner.parse_entry(job.remote_job_id)[1]:
            return (
                f"{job.name} is not in a helper queue. Force run starts a job ahead of "
                "the helper queue on a host with no queue system of its own; a cluster's "
                "scheduler decides its own order."
            )
        if job.state not in (STATE_SUBMITTED, STATE_PENDING):
            return f"{job.name} is {job.state}: only a job still waiting can be started early."
        predecessor = self.store.jobs.get(job.after_job_id) if job.after_job_id else None
        if predecessor is not None and not predecessor.is_terminal:
            return (
                f"{job.name} waits for {predecessor.name}, which has not finished. "
                "Starting it now would run it without what it waits for."
            )
        return ""

    def force_run(
        self,
        job: Job,
        on_done: Optional[Callable[[Job, bool], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
        owner=None,
    ) -> None:
        """Start a job waiting in a helper queue now, past the limits and the order.

        The host records it as running and counts its cores, so what waits
        behind it waits a little longer; nothing already running is touched.

        ``on_done(job, started)``: ``started`` is False when the job had left
        the queue by the time the host was asked -- started in its turn, or
        cancelled -- which is not a failure of this call.
        """
        fail = on_error or self.error.emit
        refusal = self.force_refusal(job)
        if refusal:
            fail(refusal)
            return
        host = self.store.hosts[job.host_id]

        def work() -> bool:
            if host.is_job_server:
                from .server_backend import backend_for

                return backend_for(host).force(job)
            transport = self.transport_for(host)
            try:
                return force_in_runner(transport, host, job)
            finally:
                transport.close()

        def done(started: bool) -> None:
            if self.store.jobs.get(job.id) is not job:
                fail("The job list changed while starting the job")
                return
            if started:
                job.force_run = True
                job.touch()
                self.store.save_jobs()
                self.job_updated.emit(job.id)
                self.message.emit(
                    f"Asked the Job Server to start {job.name} past its budget"
                    if host.is_job_server
                    else f"Started {job.name} ahead of the queue"
                )
            elif on_done is None:
                fail(not_waiting(job))
            self.poller.prime(job.host_id)
            if on_done is not None:
                on_done(job, started)

        run_async(self.pool, work, on_success=done, on_error=fail, owner=owner)

    def priority_refusal(self, job: Job) -> str:
        host = self.store.hosts.get(job.host_id)
        if host is None or not (
            host.is_job_server
            or (host.uses_remote_runner and remote_runner.parse_entry(job.remote_job_id)[1])
        ):
            return "Priority is only available for jobs in the built-in helper queue or on a Job Server"
        if job.state not in (STATE_SUBMITTED, STATE_PENDING, STATE_HELD):
            return "Only waiting jobs can change priority"
        return ""

    def set_priority(
        self, job: Job, priority: int, on_done=None, on_error=None, owner=None
    ) -> None:
        fail = on_error or self.error.emit
        try:
            priority = validate_priority(priority)
        except ValueError as exc:
            fail(str(exc))
            return
        refusal = self.priority_refusal(job)
        if refusal:
            fail(refusal)
            return
        host = self.store.hosts[job.host_id]

        def work():
            if host.is_job_server:
                from .server_backend import backend_for

                return backend_for(host).set_priority(job, priority)
            transport = self.transport_for(host)
            try:
                return set_runner_priority(transport, host, job, priority)
            finally:
                transport.close()

        def done(updated):
            if self.store.jobs.get(job.id) is not job:
                fail("The job list changed while setting priority")
                return
            if updated:
                job.priority = priority
                job.preset["priority"] = priority
                job.touch()
                self.store.save_jobs()
                self.job_updated.emit(job.id)
                self.message.emit(f"Set priority for {job.name} to {priority}")
            elif on_done is None:
                fail(not_waiting(job))
            if on_done is not None:
                on_done(job, updated)

        run_async(self.pool, work, on_success=done, on_error=fail, owner=owner)

    def set_note(self, job: Job, note: str, on_done=None, on_error=None, owner=None) -> None:
        """Replace a job's note, here and, for a Job Server job, on the server too.

        Any state: a note is only read by people. A Job Server job keeps the
        old note here if the server refuses, so the two never disagree.
        """
        fail = on_error or self.error.emit
        try:
            note = validate_note(note)
        except ValueError as exc:
            fail(str(exc))
            return
        host = self.store.hosts.get(job.host_id)
        remote = bool(host is not None and host.is_job_server and job.server_job_id)

        def work():
            if remote:
                from .server_backend import backend_for

                backend_for(host).set_note(job, note)
            return True

        def done(_):
            if self.store.jobs.get(job.id) is not job:
                fail("The job list changed while setting the note")
                return
            if note != job.note:
                from .job_metadata import history_entry

                entry = history_entry("note", note=note)
                job.note_history = [*(job.note_history or []), entry][-500:]
                self.record_event(job, "note", note=note, previous=job.note)
            job.note = note
            job.touch()
            self.store.save_jobs()
            self.job_updated.emit(job.id)
            self.message.emit(f"{'Set' if note else 'Cleared'} the note of {job.name}")
            if on_done is not None:
                on_done(job)

        if not remote:
            done(True)
            return
        run_async(self.pool, work, on_success=done, on_error=fail, owner=owner)

    def hold_refusal(self, job: Job, held: bool = True) -> str:
        host = self.store.hosts.get(job.host_id)
        if host is None or not (
            host.is_job_server
            or (host.uses_remote_runner and remote_runner.parse_entry(job.remote_job_id)[1])
        ):
            return "Hold is only available for jobs in the built-in helper queue or on a Job Server"
        if held and job.state not in (STATE_SUBMITTED, STATE_PENDING):
            return "Only waiting jobs can be held"
        if not held and job.state != STATE_HELD:
            return "Release only removes a manual hold; After conditions remain in effect"
        return ""

    def dependency_refusal(self, job: Job) -> str:
        host = self.store.hosts.get(job.host_id)
        if host is None or not (host.is_job_server and job.server_job_id):
            return "Changing After job is only available for jobs on a Job Server"
        if job.state not in (STATE_SUBMITTED, STATE_PENDING, STATE_HELD, STATE_BLOCKED):
            return "Only waiting jobs can change their After job"
        return ""

    def set_dependency(
        self,
        job: Job,
        after_job: Optional[Job],
        chain_any: bool = False,
        on_done=None,
        on_error=None,
        owner=None,
    ) -> None:
        fail = on_error or self.error.emit
        if not isinstance(chain_any, bool):
            fail("chain_any must be a boolean")
            return
        refusal = self.dependency_refusal(job)
        if refusal:
            fail(refusal)
            return
        host = self.store.hosts[job.host_id]
        after_server_id = ""
        if after_job is not None:
            if after_job.id == job.id:
                fail("A job cannot wait for itself")
                return
            if after_job.host_id != job.host_id:
                fail(f"'{after_job.name}' runs on {after_job.host_name}, not {host.name}")
                return
            after_server_id = str(after_job.server_job_id or after_job.remote_job_id or "").strip()
            if not after_server_id:
                fail(f"'{after_job.name}' has no Job Server ID yet")
                return
            seen = {job.id, after_job.id}
            cursor = self.store.jobs.get(after_job.after_job_id) if after_job.after_job_id else None
            while cursor is not None:
                if cursor.id in seen:
                    fail("That dependency would form a cycle")
                    return
                seen.add(cursor.id)
                cursor = (
                    self.store.jobs.get(cursor.after_job_id) if cursor.after_job_id else None
                )
        effective_chain_any = bool(chain_any) if after_job is not None else False

        def work():
            from .server_backend import backend_for

            return backend_for(host).set_dependency(job, after_server_id, effective_chain_any)

        def done(updated):
            if self.store.jobs.get(job.id) is not job:
                fail("The job list changed while updating its dependency")
                return
            if job.is_terminal:
                updated = False
            if updated:
                previous = job.after_job_id
                job.after_job_id = after_job.id if after_job is not None else ""
                job.chain_any = effective_chain_any
                if job.state == STATE_BLOCKED and (after_job is None or effective_chain_any):
                    job.touch(STATE_PENDING)
                else:
                    job.touch()
                self.record_event(
                    job,
                    "dependency",
                    after_job_id=job.after_job_id,
                    chain_any=job.chain_any,
                    previous_after_job_id=previous,
                )
                self.store.save_jobs()
                self.job_updated.emit(job.id)
                self.message.emit(
                    f"Set {job.name} to run after {after_job.name}"
                    if after_job is not None
                    else f"Cleared After job for {job.name}"
                )
            elif on_done is None:
                fail(not_waiting(job))
            self.poller.prime(job.host_id)
            if on_done is not None:
                on_done(job, updated)

        run_async(self.pool, work, on_success=done, on_error=fail, owner=owner)

    def set_hold(self, job: Job, held: bool, on_done=None, on_error=None, owner=None) -> None:
        fail = on_error or self.error.emit
        if not isinstance(held, bool):
            fail("held must be a boolean")
            return
        refusal = self.hold_refusal(job, held)
        if refusal:
            fail(refusal)
            return
        host = self.store.hosts[job.host_id]

        def work():
            if host.is_job_server:
                from .server_backend import backend_for

                return backend_for(host).hold(job, held)
            transport = self.transport_for(host)
            try:
                return set_runner_hold(transport, host, job, held)
            finally:
                transport.close()

        def done(updated):
            if self.store.jobs.get(job.id) is not job:
                fail("The job list changed while updating its hold")
                return
            if job.is_terminal:
                updated = False
            if updated:
                job.touch(STATE_HELD if held else STATE_PENDING)
                self.store.save_jobs()
                self.job_updated.emit(job.id)
                self.message.emit(f"{'Held' if held else 'Released manual hold for'} {job.name}")
            elif on_done is None:
                fail(not_waiting(job))
            self.poller.prime(job.host_id)
            if on_done is not None:
                on_done(job, updated)

        run_async(self.pool, work, on_success=done, on_error=fail, owner=owner)

    def recheck(
        self,
        job: Job,
        on_done: Optional[Callable[[dict], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
        owner=None,
    ) -> None:
        """Look again at a LOST job, and correct it if the host now says otherwise.

        A job that turns out to have finished is treated as if a poll had just
        found it: announced, and downloaded if it was set to be. One still in
        the queue goes back to being polled. ``on_done`` receives what was
        found, so a caller can show the evidence either way.
        """
        fail = on_error or self.error.emit
        host = self.store.hosts.get(job.host_id)
        if host is None:
            fail(f"Host profile for {job.name} no longer exists")
            return
        if job.state != STATE_LOST:
            fail(f"{job.name} is {job.state}; only a LOST job is re-checked.")
            return
        if not job.remote_job_id or not job.remote_dir:
            fail(f"{job.name} never reached the host, so there is nothing to look at.")
            return

        def work() -> dict:
            transport = self.transport_for(host)
            try:
                return recheck_job(transport, host, job)
            finally:
                transport.close()

        def done(report: dict) -> None:
            previous = job.state
            state = report.get("state", STATE_LOST)
            # The user may have removed or changed it while this was out.
            current = self.store.jobs.get(job.id)
            if current is not job or job.state != STATE_LOST:
                state = job.state
            elif state != STATE_LOST:
                if report.get("rc") is not None:
                    job.rc = report["rc"]
                if report.get("last_error"):
                    job.last_error = report["last_error"]
                if state in ACTIVE_STATES:
                    job.finished_at = 0.0
                job.touch(state)
                self.store.save_jobs()
                self.message.emit(f"Re-checked {job.name}: it is {state}, not LOST")
                if state in ACTIVE_STATES:
                    self.job_updated.emit(job.id)
                    self.poller.prime(job.host_id)
                else:
                    self._on_job_state_changed(job.id, state)
            else:
                self.message.emit(f"Re-checked {job.name}: still no sign that it finished")
            result = dict(report)
            result.update(previous_state=previous, state=state, changed=state != previous)
            if on_done is not None:
                on_done(result)

        run_async(self.pool, work, on_success=done, on_error=fail, owner=owner)

    # --- the host itself, outside any job -----------------------------------------

    def queue_change_in_flight(self, host_id: str) -> bool:
        return host_id in getattr(self, "_queue_writes", set())

    def configure_queue(self, host, changes, on_done, on_error, owner=None) -> None:
        from copy import deepcopy
        from .runner import apply_queue_limits, set_queue_paused

        if not hasattr(self, "_queue_writes"):
            self._queue_writes = set()
        self._queue_writes.add(host.id)
        snapshot = deepcopy(host)
        limits = {key: value for key, value in changes.items() if key != "paused"}
        for key, value in limits.items():
            setattr(snapshot, key, value)

        def work():
            transport = self.transport_for(snapshot)
            try:
                if limits:
                    apply_queue_limits(transport, snapshot)
                result = {}
                if "paused" in changes:
                    result["paused"] = set_queue_paused(transport, snapshot, changes["paused"])
                return result
            finally:
                transport.close()

        def done(result):
            self._queue_writes.discard(host.id)
            if self.store.hosts.get(host.id) is host:
                for key, value in limits.items():
                    setattr(host, key, value)
                if limits:
                    self.store.save_settings()
            result["limits"] = {
                key: getattr(snapshot, key)
                for key in (
                    "max_concurrent",
                    "runner_cores",
                    "runner_memory_mb",
                    "runner_gpus",
                    "runner_detect",
                )
            }
            on_done(result)

        def failed(message):
            self._queue_writes.discard(host.id)
            on_error(message)

        run_async(self.pool, work, on_success=done, on_error=failed, owner=owner)

    def host_status(
        self, host: HostProfile, on_done, on_error, stats: bool = True, owner=None
    ) -> None:
        """Load, memory and cores, and on a helper queue what runs and waits.

        One probe, asked for once -- not the Host Monitor's sampling, which
        only runs while someone is watching it.
        """

        def work() -> dict:
            from . import host_stats

            if host.is_job_server:
                # A Job Server offers no shell: it reports its own load and queue.
                from .server_backend import backend_for

                return host_stats.server_status(
                    backend_for(host).client.request("GET", "/system/resources"), stats
                )
            transport = self.transport_for(host)
            try:
                report: dict = {"stats": None, "queue": None}
                if stats:
                    command = host_stats.command_for(host.scheduler == SCHEDULER_WINDOWS)
                    result = transport.run(
                        command, timeout=max(15, int(host.connect_timeout or 10))
                    )
                    sample = host_stats.parse(result.stdout)
                    report["stats"] = {
                        "cores": sample.cores,
                        "threads": sample.threads,
                        "load": list(sample.load),
                        "loadavg": list(sample.loadavg),
                        "mem_total_mb": sample.mem_total_mb,
                        "mem_free_mb": sample.mem_free_mb,
                        "mem_used_mb": sample.mem_used_mb,
                        "gpu_usage": [list(gpu) for gpu in sample.gpu_usage],
                    }
                if host.uses_remote_runner:
                    report["queue"] = runner_queue(transport, host)
                return report
            finally:
                transport.close()

        run_async(self.pool, work, on_success=on_done, on_error=on_error, owner=owner)

    def list_host_path(
        self, host: HostProfile, path: str, depth: int, on_done, on_error, owner=None
    ) -> None:
        """Names under any directory on the host, not only a job's."""

        def work() -> List[str]:
            if host.is_job_server:
                from .server_backend import backend_for

                return backend_for(host).list_path(path, depth)
            transport = self.transport_for(host)
            try:
                return list_host_path(transport, host, path, depth)
            finally:
                transport.close()

        run_async(self.pool, work, on_success=on_done, on_error=on_error, owner=owner)

    def stat_host_path(
        self, host: HostProfile, path: str, digest: bool, on_done, on_error, owner=None
    ) -> None:
        """Whether a path exists on the host, and a file's size and sha256."""

        def work() -> dict:
            if host.is_job_server:
                from .server_backend import backend_for

                return backend_for(host).stat_path(path, digest)
            transport = self.transport_for(host)
            try:
                return stat_host_path(transport, host, path, digest)
            finally:
                transport.close()

        run_async(self.pool, work, on_success=on_done, on_error=on_error, owner=owner)

    def download_host_paths(
        self,
        host: HostProfile,
        paths: Sequence[str],
        into: str,
        on_done,
        on_error,
        overwrite: bool = False,
        owner=None,
    ) -> None:
        """Fetch files from anywhere on the host.

        ``on_done((downloaded, skipped, folder))``. With no ``into`` the folder
        is a new dated one under the download root, named for the host, so
        nothing already on disk is in the way.
        """
        local_dir = into or os.path.join(
            self.store.download_root(),
            f"{time.strftime('%Y%m%d_%H%M%S')}_{sanitize_name(host.name)}",
        )

        def work() -> tuple:
            if host.is_job_server:
                from .server_backend import backend_for

                downloaded, skipped = backend_for(host).download_paths(paths, local_dir, overwrite)
                return downloaded, skipped, local_dir
            transport = self.transport_for(host)
            try:
                downloaded, skipped = download_host_paths(
                    transport, host, list(paths), local_dir, overwrite
                )
            finally:
                transport.close()
            return downloaded, skipped, local_dir

        run_async(self.pool, work, on_success=on_done, on_error=on_error, owner=owner)

    # --- housekeeping -------------------------------------------------------

    def remove_job(self, job_id: str) -> None:
        self.store.remove_job(job_id)
        self.jobs_changed.emit()

    def reload_jobs(self) -> JobsReload:
        """Re-read the job file and announce what another instance changed.

        GUI thread only, like every other writer of the store.
        """
        result = self.store.reload_jobs()
        if result.total:
            self.jobs_changed.emit()
            # A job that arrived from the other instance is active and nothing
            # here is asking its host about it yet. start() stops the timer
            # instead when the reload left nothing active.
            self.poller.start()
        return result

    def import_server_jobs(
        self,
        on_done: Callable[[str, int], None],
        on_error: Optional[Callable[[str, str], None]] = None,
        owner=None,
    ) -> int:
        """Take in each Job Server's unfinished jobs that this list lacks.

        Jobs submitted from the server's web page, or from another computer,
        are otherwise invisible here. One request per server host, off the GUI
        thread; ``on_done(host_name, added)`` per host. Returns how many
        hosts were asked.
        """
        hosts = [host for host in self.store.hosts.values() if host.is_job_server]
        for host in hosts:
            known = {
                job.remote_job_id
                for job in self.store.jobs.values()
                if job.host_id == host.id and job.remote_job_id
            }

            def work(host=host, known=known) -> List[Job]:
                from .server_backend import backend_for

                return backend_for(host).untracked(known)

            def done(found: List[Job], host=host) -> None:
                added = self.store.adopt_jobs(found)
                if added:
                    self.jobs_changed.emit()
                    self.poller.start()
                on_done(host.name, added)

            def failed(message: str, host=host) -> None:
                if on_error is not None:
                    on_error(host.name, message)

            run_async(self.pool, work, on_success=done, on_error=failed, quiet=True, owner=owner)
        return len(hosts)

    def write_records(
        self,
        jobs: Sequence[Job],
        to_hosts: bool,
        on_done: Callable[[Dict[str, int]], None],
        on_error: Optional[Callable[[str], None]] = None,
        owner=None,
        *,
        to_results: bool = True,
        other_dir: str = "",
    ) -> None:
        """Write each job's record into its folders, from a job list.

        For jobs submitted before records existed, or a list kept from another
        computer: the list is then the only copy of who ran what, where and
        why, and this puts it beside the files it describes. Into each job's
        local results folder that exists, and, with ``to_hosts``, into its
        directory on the host -- one connection per host, a host that cannot
        be reached counted rather than stopping the rest. A Job Server writes
        its own record; only its results folder here is written.

        ``other_dir`` is a folder the results were moved to since: each job
        is matched to its folder in there (see ``locate_job_folder``), and one
        that matches nothing has its record put in ``other_dir`` itself under
        a name of its own.

        ``on_done`` receives counts: ``local``, ``remote``, ``other``,
        ``unmatched``, ``failed``, ``skipped``.
        """
        from . import PLUGIN_VERSION
        from .job_metadata import (
            FolderIndex,
            history_entry,
            locate_job_folder,
            write_local_record,
        )
        from .runner import probe_execution, write_job_record

        snapshot = [Job.from_dict(job.to_dict()) for job in jobs]
        hosts = dict(self.store.hosts)

        def work() -> Dict[str, int]:
            counts = {
                "local": 0,
                "remote": 0,
                "other": 0,
                "unmatched": 0,
                "failed": 0,
                "skipped": 0,
            }
            entry = history_entry("recorded", source="job list")
            index = FolderIndex(other_dir) if other_dir and os.path.isdir(other_dir) else None
            by_host: Dict[str, List[Job]] = {}
            for job in snapshot:
                host = hosts.get(job.host_id)
                wrote = False
                if index is not None:
                    folder = locate_job_folder(job, index)
                    try:
                        write_local_record(
                            job,
                            host,
                            folder or index.root,
                            [entry],
                            PLUGIN_VERSION,
                            per_job_name=not folder,
                        )
                        counts["other" if folder else "unmatched"] += 1
                        wrote = True
                    except OSError:
                        counts["failed"] += 1
                if to_results and job.local_dir and os.path.isdir(job.local_dir):
                    try:
                        write_local_record(job, host, job.local_dir, [entry], PLUGIN_VERSION)
                        counts["local"] += 1
                        wrote = True
                    except OSError:
                        logging.info("Job Manager: no record written in %s", job.local_dir)
                        counts["failed"] += 1
                if (
                    to_hosts
                    and host is not None
                    and not host.is_job_server
                    and job.remote_dir
                    and job.remote_job_id
                ):
                    by_host.setdefault(host.id, []).append(job)
                elif not wrote:
                    counts["skipped"] += 1
            for host_id, host_jobs in by_host.items():
                host = hosts[host_id]
                try:
                    transport = self.transport_for(host)
                except Exception:  # noqa: BLE001 - one host must not stop the others
                    counts["failed"] += len(host_jobs)
                    continue
                try:
                    for job in host_jobs:
                        try:
                            execution = probe_execution(transport, host, job)
                            if not execution:
                                # The directory is gone from the host.
                                counts["failed"] += 1
                                continue
                            write_job_record(transport, host, job, [entry], execution)
                            counts["remote"] += 1
                        except Exception:  # noqa: BLE001 - e.g. a directory since deleted
                            logging.info(
                                "Job Manager: no record written for %s on %s", job.name, host.name
                            )
                            counts["failed"] += 1
                finally:
                    transport.close()
            return counts

        run_async(
            self.pool, work, on_success=on_done, on_error=on_error or self.error.emit, owner=owner
        )

    def restore_from_host(
        self,
        host: HostProfile,
        on_done: Callable[[int, int], None],
        on_error: Optional[Callable[[str], None]] = None,
        owner=None,
    ) -> None:
        """Take back into this list every job the host still has a record of.

        For a list that was lost or cleared, or a second computer: each job
        directory under the host's root carries a record of the job (see
        :mod:`job_metadata`), and from it the job returns whole -- settings,
        notes, history -- and is polled and fetched like any other. A Job
        Server is asked for its jobs instead, finished ones included.

        Finished jobs come back finished, read from their sentinels, so none of
        them sets off a notification or a download as it arrives.
        ``on_done(added, found)``.
        """
        fail = on_error or self.error.emit
        known = {
            job.remote_job_id
            for job in self.store.jobs.values()
            if job.host_id == host.id and job.remote_job_id
        }

        def work() -> List[Job]:
            if host.is_job_server:
                from .server_backend import backend_for

                return backend_for(host).untracked(known, include_finished=True)
            from .job_metadata import job_from_records
            from .runner import _read_sentinels, find_job_records

            transport = self.transport_for(host)
            try:
                jobs = []
                for record in find_job_records(transport, host):
                    job = job_from_records(record, None, {host.id: host})
                    if job is None or not job.remote_dir or not job.remote_job_id:
                        continue
                    # This host was asked, so this is its job, whatever
                    # profile id the record was written under.
                    job.host_id, job.host_name, job.scheduler = host.id, host.name, host.scheduler
                    if job.remote_job_id in known:
                        continue
                    jobs.append(job)
                if jobs:
                    for job, outcome in zip(jobs, _read_sentinels(transport, jobs)):
                        if outcome in (STATE_DONE, STATE_FAILED):
                            job.state = outcome
                            job.finished_at = job.finished_at or job.submitted_at
                        elif job.state not in TERMINAL_STATES and not job.is_active:
                            # No sentinel and no recorded end: the poll decides
                            # whether it still runs or was lost. A recorded end
                            # (cancelled before the trap could write) stands.
                            job.state = STATE_SUBMITTED
                return jobs
            finally:
                transport.close()

        def done(found: List[Job]) -> None:
            added = self.store.adopt_jobs(found)
            if added:
                self.jobs_changed.emit()
                self.poller.start()
            on_done(added, len(found))

        run_async(self.pool, work, on_success=done, on_error=fail, owner=owner)

    def shutdown(self) -> None:
        from . import host_sampler

        if self._shutting_down:
            return
        self._shutting_down = True
        self.shutting_down.emit()
        self.poller.shutdown()
        shutdown_pool(self.pool, after_clear=lambda: host_sampler.shutdown_for(self))
        self.deleteLater()
        logging.debug("Job Manager: service shut down")
