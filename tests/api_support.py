"""Shared pieces for the API tests: a service that never leaves the machine,
and a way to make a blocking client call while Qt's event loop runs.

Qt is imported inside :func:`in_thread` rather than at module level, because
:mod:`tests.test_api_core` imports this file and runs on the CI job that
installs only pytest.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Callable, List, Optional

from job_manager.models import Job


class FakeSignal:
    """Just enough of a Signal for the handler paths that use one."""

    def __init__(self) -> None:
        self.slots: List[Callable] = []

    def connect(self, slot: Callable) -> None:
        self.slots.append(slot)

    def disconnect(self, slot: Callable) -> None:
        if slot not in self.slots:
            raise TypeError("not connected")
        self.slots.remove(slot)

    def emit(self, *args: Any) -> None:
        for slot in list(self.slots):
            slot(*args)


class FakeService:
    """A JobService that records calls instead of touching a host."""

    def __init__(self, job_store: Any) -> None:
        self.store = job_store
        self.results_ready = FakeSignal()
        self.download_failed = FakeSignal()
        self.error = FakeSignal()
        self.submitted: List[tuple] = []
        self.cancelled: List[tuple] = []
        self.downloads: List[tuple] = []
        self.tails: List[tuple] = []
        self.listings: List[str] = []
        self.removed: List[str] = []
        self.download_returns = True
        #: Job ids whose download is still running, for ``download_in_flight``.
        self.in_flight: set = set()
        self._tail_done: Optional[Callable] = None
        self._tail_error: Optional[Callable] = None
        self._list_ok: Optional[Callable] = None
        self._list_error: Optional[Callable] = None
        self.answers: dict = {}
        self.fail_with: str = ""
        self.refusal: str = ""

    def submit(self, host, preset, name, files, **kwargs):
        job = Job(
            name=name or (os.path.basename(files[0]) if files else "job"),
            host_id=host.id,
            host_name=host.name,
            scheduler=host.scheduler,
            input_files=list(files),
            command=preset.command_template,
            preset=preset.to_dict(),
            priority=preset.priority,
        )
        self.submitted.append((host, preset, name, list(files), dict(kwargs)))
        self.store.add_job(job)
        return job

    def cancel(self, job, release_dependents=True):
        self.cancelled.append((job.id, release_dependents))

    def download(self, job, into="", names=None):
        self.downloads.append((job.id, into, list(names) if names else None))
        return self.download_returns

    def download_in_flight(self, job_id):
        return job_id in self.in_flight

    def tail_file(self, job, filename, lines=200, on_done=None, on_error=None):
        self.tails.append((job.id, filename, lines))
        self._tail_done = on_done
        self._tail_error = on_error

    def list_remote_results(self, job, on_ok, on_error):
        self.listings.append(job.id)
        self._list_ok = on_ok
        self._list_error = on_error

    def remove_job(self, job_id):
        self.removed.append(job_id)
        self.store.remove_job(job_id)

    # --- forcing, re-checking, and the host itself ---------------------------
    #: Each of these answers at once, with whatever the test put in
    #: ``answers`` -- or reports ``fail_with`` if that is set.

    def _answer(self, key, on_done, on_error, default=None):
        if self.fail_with:
            on_error(self.fail_with)
        else:
            on_done(self.answers.get(key, default))

    def force_refusal(self, job):
        return self.refusal

    def priority_refusal(self, job):
        return self.refusal

    def hold_refusal(self, job, held=True):
        return self.refusal

    def set_hold(self, job, held, on_done=None, on_error=None, owner=None):
        if self.fail_with:
            on_error(self.fail_with)
        else:
            updated = self.answers.get("hold", True)
            if updated:
                job.state = "HELD" if held else "PENDING"
            on_done(job, updated)

    def set_priority(self, job, priority, on_done=None, on_error=None, owner=None):
        if self.fail_with:
            on_error(self.fail_with)
        else:
            updated = self.answers.get("priority", True)
            if updated:
                job.priority = priority
            on_done(job, updated)

    def force_run(self, job, on_done=None, on_error=None, owner=None):
        self.forced = getattr(self, "forced", []) + [job.id]
        if self.fail_with:
            on_error(self.fail_with)
            return
        on_done(job, self.answers.get("force", True))

    def recheck(self, job, on_done=None, on_error=None, owner=None):
        self._answer("recheck", on_done, on_error, {})

    def queue_change_in_flight(self, host_id):
        return False

    def configure_queue(self, host, changes, on_done, on_error):
        self.queue_changes = (host.id, changes)
        self._answer("configure_queue", on_done, on_error, changes)

    def host_status(self, host, on_done, on_error, stats=True, owner=None):
        self.status_calls = getattr(self, "status_calls", []) + [(host.id, stats)]
        self._answer("status", on_done, on_error, {"stats": None, "queue": None})

    def server_policy(self, host, digest, on_done, on_error, owner=None):
        self.policy_calls = getattr(self, "policy_calls", []) + [(host.id, digest)]
        self._answer("policy", on_done, on_error, {"enabled": False})

    def list_host_path(self, host, path, depth, on_done, on_error, owner=None):
        self.listed_paths = getattr(self, "listed_paths", []) + [(path, depth)]
        self._answer("files", on_done, on_error, [])

    def stat_host_path(self, host, path, digest, on_done, on_error, owner=None):
        self.stated = getattr(self, "stated", []) + [(path, digest)]
        self._answer("stat", on_done, on_error, {})

    def download_host_paths(
        self, host, paths, into, on_done, on_error, overwrite=False, owner=None
    ):
        self.host_downloads = getattr(self, "host_downloads", []) + [(list(paths), into, overwrite)]
        if self.fail_with:
            on_error(self.fail_with)
            return
        downloaded, skipped = self.answers.get("download", ([], []))
        on_done((downloaded, skipped, into or "/downloads/auto"))


def when_ready(is_ready: Callable[[], Any], fn: Callable[[], Any], timeout: float = 10.0) -> None:
    """Run *fn* on the GUI thread as soon as *is_ready()* holds.

    These tests have to complete a request the handler is still waiting on,
    and the waiter does not exist until the request has crossed a socket and
    been marshalled onto the GUI thread. A fixed delay guesses how long that
    takes; on a loaded CI runner the guess is wrong, ``fn`` fires into a
    signal nothing is connected to yet, the reply never comes, and the test
    fails as a 15-second hang nowhere near its cause. Waiting for the
    condition instead of the clock removes the guess entirely.

    Bounded on purpose: an unbounded chain of singleShots would outlive a
    test that never satisfies the condition and fire into the next one.
    """
    from PySide6.QtCore import QTimer

    deadline = time.monotonic() + timeout

    def poll() -> None:
        if is_ready():
            fn()
        elif time.monotonic() < deadline:
            QTimer.singleShot(0, poll)

    QTimer.singleShot(0, poll)


def in_thread(fn: Callable[[], Any], timeout: float = 15.0) -> Any:
    """Run ``fn`` off the main thread while the main thread pumps Qt events.

    The API marshals every handler onto the GUI thread and the caller waits, so
    a test that simply called the client here would deadlock: the thread the
    handler needs would be the one blocked on the reply.
    """
    from PySide6.QtWidgets import QApplication

    box: dict = {}

    def run() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - re-raised on the caller's thread
            box["error"] = exc

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    deadline = time.time() + timeout
    while worker.is_alive() and time.time() < deadline:
        QApplication.processEvents()
        time.sleep(0.005)
    worker.join(1.0)
    if worker.is_alive():
        raise AssertionError("the request never finished")
    if "error" in box:
        raise box["error"]
    return box.get("value")
