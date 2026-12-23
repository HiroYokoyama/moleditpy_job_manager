"""Submission orchestration; the JobService remains the public QObject facade."""

from __future__ import annotations

import copy
import os
import shutil
import tempfile
import time
from typing import List, Optional

from .models import (
    STATE_DONE,
    STATE_FAILED,
    STATE_UPLOADING,
    HostProfile,
    Job,
    SubmitPreset,
    sanitize_name,
)
from .result_files import file_digest, file_stamp
from .runner import submit_job, submit_to_runner
from .tasks import run_async


#: Inputs up to this size together are copied when Submit is pressed. Larger
#: ones are only compared, so the window does not stop to copy gigabytes.
SNAPSHOT_BYTES = 64 * 1024 * 1024


class InputSnapshot:
    """The input files as they were when Submit was pressed.

    The upload can start much later, behind other transfers or while a chained
    job waits for its predecessor, and by then the same file may hold the next
    calculation.
    """

    def __init__(self, paths: List[str]):
        self.paths = list(paths)
        self._folder = ""
        self._stamps = {}
        try:
            total = sum(os.path.getsize(path) for path in paths)
            if total <= SNAPSHOT_BYTES:
                self._folder = tempfile.mkdtemp(prefix="moleditpy_submit_")
                self.paths = [self._copy(index, path) for index, path in enumerate(paths)]
                return
        except OSError:
            # A missing or unreadable input is reported by the upload.
            self.remove()
            self.paths = list(paths)
        self._stamps = {path: file_stamp(path) for path in paths}

    def _copy(self, index: int, path: str) -> str:
        # A folder each: two inputs with one name are refused later, by name.
        folder = os.path.join(self._folder, str(index))
        os.mkdir(folder)
        return shutil.copy2(path, os.path.join(folder, os.path.basename(path)))

    def check(self) -> None:
        """Refuse a file too large to copy that has changed since."""
        for path, stamp in self._stamps.items():
            if stamp is not None and file_stamp(path) != stamp:
                raise ValueError(
                    f"{os.path.basename(path)} was changed after Submit was pressed and before "
                    "it was uploaded; the job was not submitted. Submit it again."
                )

    def digests(self) -> dict:
        return {
            os.path.basename(path): file_digest(path) for path in self.paths if os.path.isfile(path)
        }

    def remove(self) -> None:
        if self._folder:
            shutil.rmtree(self._folder, ignore_errors=True)
            self._folder = ""


class SubmissionWorkflow:
    def __init__(self, service):
        self.service = service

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

        ``download_all``, ``beside_input`` and ``download_root`` are this
        submission's own choices; ``None`` takes the default from Settings.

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
        from .models import validate_note, validate_priority

        note = validate_note(note)
        priority = validate_priority(preset.priority)
        if priority and not host.uses_remote_runner:
            raise ValueError("Priority is only supported by the built-in helper queue")
        if force_after_previous:
            if not force_run or not host.uses_remote_runner:
                raise ValueError("Waiting for a previous forced job requires helper Force run")
            if after_job is not None or start_after:
                raise ValueError(
                    "Force waiting cannot be combined with another dependency or start time"
                )
            after_job = self.service.store.forced_tail(host.id)
            chain_any = True
        job = Job(
            name=name or self._default_name(local_files, remote_input, remote_dir),
            host_id=host.id,
            host_name=host.name,
            scheduler=host.scheduler,
            input_files=list(local_files),
            fetch_globs=list(preset.fetch_globs),
            auto_download=preset.auto_download if auto_download is None else auto_download,
            local_dir=self._local_dir_for(
                name or "job", local_files, beside_input=beside_input, download_root=download_root
            ),
            download_all=bool(
                self.service.store.get_pref("download_every_output", False)
                if download_all is None
                else download_all
            ),
            preset=preset.to_dict(),
            after_job_id=after_job.id if after_job is not None else "",
            chain_any=bool(chain_any),
            start_after=float(start_after or 0.0),
            remote_dir=(remote_dir or "").strip(),
            remote_dir_provided=bool((remote_dir or "").strip()),
            remote_input=(remote_input or "").strip(),
            force_run=bool(force_run),
            priority=priority,
            note=note,
        )
        if job.note:
            from .job_metadata import history_entry

            job.note_history = [history_entry("note", note=job.note)]
        job.touch(STATE_UPLOADING)
        try:
            self.service.store.add_job(job)
        except OSError:
            # No worker will ever settle a record that could not be saved.
            self.service.store.jobs.pop(job.id, None)
            self.service.store.invalidate_chains()
            raise
        self.service.jobs_changed.emit()
        # Basename is the same either way, so {input} means the same thing for both.
        snapshot = InputSnapshot(list(upload_files) if upload_files else list(local_files))
        to_upload = snapshot.paths

        worker_job = copy.deepcopy(job)
        worker_host = copy.deepcopy(host)
        worker_preset = copy.deepcopy(preset)

        def work() -> Job:
            try:
                return submit_now()
            finally:
                snapshot.remove()

        def submit_now() -> Job:
            job, host, preset = worker_job, worker_host, worker_preset
            job.input_digests = snapshot.digests()
            if host.is_job_server:
                from .server_backend import backend_for

                if relay_source_dir or relay_filenames:
                    raise ValueError("Job Server file relay is not supported")
                if after_job and after_job.host_id != host.id:
                    raise ValueError("Job Server predecessor belongs to another host")
                after_id = (
                    self.service._chain_pid(after_job, require_success=not job.chain_any)
                    if after_job
                    else ""
                )
                # Empty for a predecessor that already ended in a way this job
                # accepts: nothing is left to wait for, as on the SSH path.
                if after_job and not after_id and not after_job.is_terminal:
                    raise ValueError("Job Server predecessor has not been submitted on this host")
                snapshot.check()
                return backend_for(host).submit(preset, job, to_upload, after_id or None)
            # Resolved here, not at dispatch: reading the pid too early (before
            # submission) chained the second of two quick submissions behind
            # nothing, so both ran at once.
            #
            # And before opening the transport, not after: this can wait up to
            # two minutes and needs no connection, so opening first held an
            # idle ssh/ControlMaster the whole time.
            run_after = self.service._chain_pid(after_job, require_success=not job.chain_any)
            snapshot.check()
            transport = self.service.transport_for(host)
            try:
                if host.uses_remote_runner:
                    # Wait before enqueueing: the helper treats a predecessor
                    # absent from its directories as a permanently blocked job.
                    return submit_to_runner(
                        transport,
                        host,
                        preset,
                        job,
                        to_upload,
                        after_job=after_job if run_after else None,
                        relay_source_dir=relay_source_dir,
                        relay_filenames=relay_filenames or (),
                        force=job.force_run,
                    )
                return submit_job(
                    transport,
                    host,
                    preset,
                    job,
                    to_upload,
                    run_after=run_after,
                    start_after=job.start_after,
                    run_after_any=job.chain_any,
                    relay_source_dir=relay_source_dir,
                    relay_filenames=relay_filenames or (),
                )
            finally:
                transport.close()

        run_async(
            self.service.pool,
            work,
            on_success=lambda result: (
                self._on_submitted(result) if self.service.store.jobs.get(job.id) is job else None
            ),
            on_error=lambda msg: (
                self._on_submit_failed(job.id, msg)
                if self.service.store.jobs.get(job.id) is job
                else None
            ),
        )
        return job

    @staticmethod
    def _default_name(local_files: List[str], remote_input: str, remote_dir: str) -> str:
        """A name for a job the user did not name, from whatever it is about."""
        if local_files:
            return os.path.basename(local_files[0])
        if remote_input:
            return os.path.basename(remote_input)
        if remote_dir:
            return os.path.basename(remote_dir.rstrip("/\\")) or "job"
        return "job"

    def _chain_pid(
        self, after_job: Optional[Job], timeout: float = 120.0, *, require_success: bool = True
    ) -> str:
        """The predecessor's remote pid, waiting for its submission if needed.

        Called from a worker thread. A failed or timed-out submission must
        not silently turn an after-success dependency into an independent job.
        """
        if after_job is None:
            return ""
        # Monotonic: a clock set back by NTP or a DST bug would stretch the wait.
        deadline = time.monotonic() + timeout
        while not after_job.remote_job_id and time.monotonic() < deadline:
            if getattr(self.service, "_shutting_down", False):
                raise RuntimeError("Job Manager is shutting down")
            if after_job.is_terminal:
                if not require_success or after_job.state == STATE_DONE:
                    return ""
                raise ValueError(
                    f"Predecessor {after_job.name} failed before submission; the dependent job was not submitted"
                )
            time.sleep(0.2)
        if not after_job.remote_job_id:
            raise TimeoutError(
                f"Predecessor {after_job.name} has not reached the queue; the dependent job was not submitted"
            )
        return after_job.remote_job_id

    def _local_dir_for(
        self,
        name: str,
        local_files: Optional[List[str]] = None,
        *,
        beside_input: Optional[bool] = None,
        download_root: Optional[str] = None,
    ) -> str:
        """Where this job's results will land.

        Beside the input by default. Falls back to the download root when
        there's nothing to sit beside, or that directory isn't writable.
        """
        if beside_input is None:
            beside_input = bool(self.service.store.get_pref("download_beside_input", True))
        if beside_input:
            for path in local_files or []:
                directory = os.path.dirname(os.path.abspath(path))
                if directory and os.path.isdir(directory) and os.access(directory, os.W_OK):
                    return directory
        stamp = time.strftime("%Y%m%d_%H%M%S")
        root = (download_root or "").strip()
        root = os.path.expanduser(root) if root else self.service.store.download_root()
        return os.path.join(root, f"{stamp}_{sanitize_name(name)}")

    def _on_submitted(self, job: Job) -> None:
        stored = self.service.store.jobs.get(job.id)
        if stored is not None and stored is not job:
            # The worker mutated its own copy; carry the results across.
            for field in (
                "server_job_id",
                "server_id",
                "owner_user_id",
                "execution_os",
                "last_server_state",
            ):
                setattr(stored, field, getattr(job, field))
            stored.remote_dir = job.remote_dir
            stored.remote_input = job.remote_input
            stored.remote_job_id = job.remote_job_id
            stored.log_file = job.log_file
            # The poller reads the sentinel by this name; wrong name reads as LOST.
            stored.script_name = job.script_name
            stored.sentinel_name = job.sentinel_name
            stored.command = job.command
            stored.submitted_at = job.submitted_at
            stored.input_digests = job.input_digests
            stored.last_error = job.last_error
            stored.touch(job.state)
        self.service.store.save_jobs()
        self.service.message.emit(f"Submitted {job.name} as {job.remote_job_id}")
        if job.last_error:
            # Queued, but the helper that starts it could not be reached.
            self.service.error.emit(f"{job.name}: {job.last_error}")
        # prime, not start: the first status query comes seconds later, not a full interval.
        self.service.poller.prime(job.host_id)
        self.service.job_updated.emit(job.id)
        self.service.jobs_changed.emit()

    def _on_submit_failed(self, job_id: str, message: str) -> None:
        job = self.service.store.jobs.get(job_id)
        if job is not None:
            job.last_error = message
            job.touch(STATE_FAILED)
            self.service.store.save_jobs()
            self.service.job_updated.emit(job_id)
        self.service.error.emit(f"Submission failed: {message}")
        self.service.jobs_changed.emit()
