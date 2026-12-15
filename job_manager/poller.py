"""Background execution: one timer, a thread pool, and per-host backoff.

One status call per host per cycle, not per job. Failures log at ``warning``,
not ``error`` -- the host pops a modal dialog per ``logging.error`` (app
4.3.0+), which from a timer would storm the user.

The GUI thread is the only writer of the job store; workers return plain data
through signals.
"""

from __future__ import annotations

import logging
import random
import time
from typing import Callable, Dict, List, Optional

from PySide6.QtCore import QObject, QThreadPool, QTimer, Signal

from .models import ACTIVE_STATES, HostProfile, Job
from .runner import poll_host, poll_runner
from .store import JobStore
from .tasks import _SignalRunnable
from .transport.base import TransportError

#: Ceiling for the error backoff, in seconds.
MAX_BACKOFF = 900
#: The same for a Job Server. The long ceiling spares an SSH host (and its
#: fail2ban) a login storm; a Job Server answers a poll cheaply, and a server
#: whose name lookup dropped out for a minute must not then sit unpolled for
#: a quarter of an hour, looking as if only a restart would bring it back.
JOB_SERVER_MAX_BACKOFF = 120
#: Only stops a double click or a held F5 from launching overlapping polls.
MANUAL_REFRESH_COOLDOWN = 1.0
#: How soon a host is asked after a job is handed to it, instead of waiting a
#: full interval while the table still says SUBMITTED.
FIRST_POLL_SECONDS = 5.0


class _WorkerSignals(QObject):
    # host_id, {job_id: state}, {job_id: rc}, {job_id: message}
    finished = Signal(str, dict, dict, dict, dict, dict)
    failed = Signal(str, str)  # host_id, message


class _PollTask(_SignalRunnable):
    """Polls one host on a pool thread."""

    def __init__(self, host: HostProfile, jobs: List[Job], transport_factory: Callable) -> None:
        super().__init__(_WorkerSignals)
        self.host = host
        self.jobs = jobs
        self.transport_factory = transport_factory

    def run(self) -> None:  # pragma: no cover - exercised via run_sync in tests
        self._run_then_release()

    def run_sync(self) -> None:
        """The body, callable directly so tests need no thread pool."""
        transport = None
        notes_before = {job.id: job.note for job in self.jobs}
        try:
            if self.host.is_job_server:
                from .server_backend import backend_for

                updates = backend_for(self.host).poll(self.jobs)
            else:
                transport = self.transport_factory(self.host)
            if self.host.is_job_server:
                pass
            elif self.host.uses_remote_runner:
                updates = poll_runner(transport, self.host, self.jobs)
            else:
                updates = poll_host(transport, self.host, self.jobs)
        except (TransportError, ValueError, OSError) as exc:
            message = None
            if self.host.is_job_server:
                from .server_backend import describe_unreachable

                message = describe_unreachable(exc, self.host.server_url)
            self.signals.failed.emit(self.host.id, message or str(exc))
            return
        except Exception as exc:  # a backend may raise anything; never kill the pool
            logging.warning("Job Manager: unexpected poll error: %s", exc, exc_info=True)
            self.signals.failed.emit(self.host.id, str(exc))
            return
        finally:
            # Must close here too: skipping it leaked a ControlMaster socket
            # (or paramiko connection) on every poll for the life of the session.
            if transport is not None:
                try:
                    transport.close()
                except Exception:
                    logging.debug("Job Manager: poll transport close failed", exc_info=True)
        # These are private copies (pool thread), so carry results back as data
        # for the GUI thread to apply -- writing onto the copy lost them silently.
        exit_codes = {job.id: job.rc for job in self.jobs if job.rc is not None}
        errors = {job.id: job.last_error for job in self.jobs if job.last_error}
        positions = {job.id: job.server_queue_ahead for job in self.jobs}
        # Only notes the server changed: an unchanged copy must not undo an
        # edit made here while the poll was out.
        notes = {job.id: job.note for job in self.jobs if job.note != notes_before.get(job.id)}
        self.signals.finished.emit(self.host.id, updates, exit_codes, errors, positions, notes)


class JobPoller(QObject):
    """Drives periodic status checks for every host with active jobs."""

    job_updated = Signal(str, str)  # job_id, new_state
    host_error = Signal(str, str)  # host_id, message
    poll_started = Signal(str)  # host_id
    poll_finished = Signal(str)  # host_id

    def __init__(
        self,
        store: JobStore,
        transport_factory: Callable,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self.store = store
        self.transport_factory = transport_factory
        self.pool = QThreadPool(self)
        self._shutting_down = False
        # Polling is I/O bound and login nodes dislike bursts; two at a time.
        self.pool.setMaxThreadCount(2)
        self._in_flight: Dict[str, bool] = {}
        self._poll_sources: dict = {}
        self._poll_states: dict = {}
        self._backoff: Dict[str, float] = {}
        self._next_poll: Dict[str, float] = {}
        self._last_manual = 0.0
        #: Fires once, soon after a submission; see :meth:`prime`. A member (not
        #: QTimer.singleShot) so it can be stopped at shutdown.
        self._kickoff = QTimer(self)
        self._kickoff.setSingleShot(True)
        self._kickoff.timeout.connect(self._on_kickoff)
        #: Hosts a submission has just been made to.
        self._primed: set = set()
        self._kickoff_until = 0.0
        self.timer = QTimer(self)
        self.timer.setSingleShot(False)
        self.timer.timeout.connect(self.tick)

    # --- lifecycle ----------------------------------------------------------

    def interval_ms(self) -> int:
        """How often :meth:`tick` runs: the shortest interval any host with an
        active job wants. Each host is still only asked when it is due, so a
        host set slower than this is skipped on the ticks in between."""
        seconds = self.store.poll_interval
        for host_id in self.store.active_jobs_by_host():
            seconds = min(seconds, self.store.poll_interval_for(host_id))
        return int(seconds * 1000)

    def start(self) -> None:
        """Begin (or resume) polling if any job is active."""
        if self._shutting_down:
            return
        if not self.store.active_jobs():
            self.stop()
            return
        self.timer.setInterval(self.interval_ms())
        if not self.timer.isActive():
            self.timer.start()

    def stop(self) -> None:
        if self.timer.isActive():
            self.timer.stop()

    def reschedule(self) -> None:
        """Apply a changed interval preference without losing the timer."""
        if self._shutting_down:
            return
        was_active = self.timer.isActive()
        self.timer.setInterval(self.interval_ms())
        if was_active:
            self.timer.start()
        else:
            self.start()

    def prime(self, host_id: str = "") -> None:
        """Ask this host again shortly, whatever the interval says.

        Called on submit, so the table doesn't sit on SUBMITTED for a whole
        interval. Every submission re-primes, even during a pending kickoff --
        otherwise a job handed over mid-kickoff could miss the query entirely.
        """
        if self._shutting_down:
            return
        if host_id:
            self._next_poll.pop(host_id, None)
            self._backoff.pop(host_id, None)
            self._primed.add(host_id)
        self.start()
        self._kickoff_until = time.time() + FIRST_POLL_SECONDS
        if not self._kickoff.isActive():
            self._kickoff.start(int(FIRST_POLL_SECONDS * 1000))

    def _on_kickoff(self) -> None:
        # Re-assert due-ness: a poll finished meanwhile put the host back on
        # the normal interval, which would skip it here otherwise.
        for host_id in self._primed:
            self._next_poll.pop(host_id, None)
            self._backoff.pop(host_id, None)
        active = self.store.active_jobs()
        if active:
            self.tick()
        if active and time.time() < self._kickoff_until:
            self._kickoff.start(int(FIRST_POLL_SECONDS * 1000))
        else:
            self._kickoff.stop()
            self._primed.clear()

    def shutdown(self) -> None:
        self._shutting_down = True
        self._kickoff_until = 0.0
        self._primed.clear()
        self._kickoff.stop()
        self.stop()
        self.pool.clear()
        self.pool.waitForDone()
        self._in_flight.clear()
        self._poll_states.clear()

    # --- polling ------------------------------------------------------------

    def _due(self, host_id: str, now: float) -> bool:
        if self._in_flight.get(host_id):
            return False
        return now >= self._next_poll.get(host_id, 0.0)

    def tick(self, force: bool = False) -> int:
        """Dispatch one poll per eligible host. Returns how many were started."""
        if self._shutting_down:
            return 0
        now = time.time()
        grouped = self.store.active_jobs_by_host()
        if not grouped:
            self.stop()
            return 0

        started = 0
        for host_id, jobs in grouped.items():
            host = self.store.hosts.get(host_id)
            if host is None:
                continue
            if not force and not self._due(host_id, now):
                continue
            if self._in_flight.get(host_id):
                continue
            self._in_flight[host_id] = True
            self._poll_sources[host_id] = (self.store.jobs_path, {job.id: job for job in jobs})
            self._poll_states[host_id] = {job.id: job.state for job in jobs}
            self.poll_started.emit(host_id)
            # Copies: the task runs on a pool thread, but the store is GUI-thread-only.
            task = _PollTask(
                host, [Job.from_dict(job.to_dict()) for job in jobs], self.transport_factory
            )
            task.signals.finished.connect(self._on_poll_finished)
            task.signals.failed.connect(self._on_poll_failed)
            self.pool.start(task)
            started += 1
        return started

    def refresh_now(self) -> bool:
        """Manual refresh, rate limited. Returns False if it was too soon."""
        if self._shutting_down:
            return False
        now = time.time()
        if now - self._last_manual < MANUAL_REFRESH_COOLDOWN:
            return False
        self._last_manual = now
        self._backoff.clear()
        self._next_poll.clear()
        self.tick(force=True)
        self.start()
        return True

    # --- results (GUI thread) -----------------------------------------------

    def _schedule_next(self, host_id: str, delay: float) -> None:
        # +/-10% jitter keeps several hosts from synchronising into a burst.
        jitter = delay * 0.1
        self._next_poll[host_id] = time.time() + max(1.0, delay + random.uniform(-jitter, jitter))

    def _on_poll_finished(
        self,
        host_id: str,
        updates: dict,
        exit_codes: Optional[dict] = None,
        errors: Optional[dict] = None,
        positions: Optional[dict] = None,
        notes: Optional[dict] = None,
    ) -> None:
        if self._shutting_down:
            return
        self._in_flight[host_id] = False
        self._backoff.pop(host_id, None)
        self._schedule_next(host_id, float(self.store.poll_interval_for(host_id)))

        # Recorded even when state is unchanged (e.g. resubmit fails the same way).
        recorded = False
        # Only jobs still active here. The poll read a copy taken when it was
        # dispatched; a job the user cancelled while it was in flight is
        # CANCELLED now, and the copy's RUNNING -- or the LOST it became once
        # the queue no longer listed it -- would have overwritten that.
        source = self._poll_sources.pop(host_id, None)
        states = self._poll_states.pop(host_id, {})
        live = {
            job_id
            for job_id, job in self.store.jobs.items()
            if job.is_active
            and job.state == states.get(job_id, job.state)
            and (
                source is None
                or (source[0] == self.store.jobs_path and source[1].get(job_id) is job)
            )
        }
        exit_codes = {k: v for k, v in (exit_codes or {}).items() if k in live}
        errors = {k: v for k, v in (errors or {}).items() if k in live}
        updates = {k: v for k, v in (updates or {}).items() if k in live}
        # Display only: a changed position alone is not worth a write to disk.
        for job_id, ahead in (positions or {}).items():
            job = self.store.jobs.get(job_id)
            if job is not None and job_id in live:
                job.server_queue_ahead = ahead
        for job_id, code in exit_codes.items():
            job = self.store.jobs.get(job_id)
            if job is not None and job.rc != code:
                job.rc = code
                recorded = True
        host = self.store.hosts.get(host_id)
        for job_id, note in (notes or {}).items():
            job = self.store.jobs.get(job_id)
            if job is not None and job_id in live and job.note != note:
                from .job_metadata import history_entry

                # The worker's own history entry was on its copy, and is gone.
                source = "Job Server" if host is not None and host.is_job_server else None
                entry = history_entry("note", note=note, source=source)
                job.note_history = [*(job.note_history or []), entry][-500:]
                job.note = note
                recorded = True
        for job_id, message in (errors or {}).items():
            job = self.store.jobs.get(job_id)
            if job is not None and message and job.last_error != message:
                job.last_error = message
                recorded = True

        applied: List[tuple] = []
        for job_id, state in (updates or {}).items():
            job = self.store.jobs.get(job_id)
            if job is None or job.state == state:
                continue
            job.touch(state)
            applied.append((job_id, state))
        # Persist before announcing: a listener reacts synchronously (auto-download
        # moves the job to DOWNLOADING), so saving after would write that instead.
        if applied or recorded:
            self.store.save_jobs()
        for job_id, state in applied:
            self.job_updated.emit(job_id, state)
        if not self.store.active_jobs():
            self.stop()
        self.poll_finished.emit(host_id)

    def _on_poll_failed(self, host_id: str, message: str) -> None:
        self._poll_sources.pop(host_id, None)
        self._poll_states.pop(host_id, None)
        if self._shutting_down:
            return
        self._in_flight[host_id] = False
        interval = float(self.store.poll_interval_for(host_id))
        previous = self._backoff.get(host_id, interval)
        host = self.store.hosts.get(host_id)
        ceiling = JOB_SERVER_MAX_BACKOFF if host is not None and host.is_job_server else MAX_BACKOFF
        delay = min(max(ceiling, interval), max(interval, previous * 2))
        self._backoff[host_id] = delay
        self._schedule_next(host_id, delay)
        logging.warning("Job Manager: poll of host %s failed: %s", host_id, message)
        self.host_error.emit(host_id, message)
        self.poll_finished.emit(host_id)

    # --- introspection for the UI / tests -----------------------------------

    def backoff_for(self, host_id: str) -> float:
        return self._backoff.get(host_id, 0.0)

    def is_in_flight(self, host_id: str) -> bool:
        return bool(self._in_flight.get(host_id))


__all__ = ["JobPoller", "MAX_BACKOFF", "MANUAL_REFRESH_COOLDOWN", "ACTIVE_STATES"]
