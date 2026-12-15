"""Cancelling one job of a helper chain releases the jobs behind it first.

The cancel and the release are separate commands. Sent cancel first, a pass of
the helper landing between them found a predecessor that had ended with no exit
code and set the dependent aside; the release then found nothing waiting and
said nothing, and the job the user chose to keep failed as "Queued behind a job
that did not succeed".
"""

import os
import shutil
import tempfile
import unittest

import pytest

pytest.importorskip("PySide6.QtCore", reason="PySide6 is not installed")

from job_manager.models import (  # noqa: E402
    MODE_RUNNER,
    SCHEDULER_SHELL,
    SCHEDULER_WINDOWS,
    STATE_PENDING,
    STATE_RUNNING,
    Job,
)
from job_manager.remote_runner import entry_name  # noqa: E402
from job_manager.service import JobService  # noqa: E402
from job_manager.store import JobStore  # noqa: E402

from .fakes import FakeTransport, make_host  # noqa: E402
from .test_poller import SyncPool  # noqa: E402


class CancelOrderCase(unittest.TestCase):
    scheduler = SCHEDULER_SHELL
    suffix = ".sh"

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cancel_order_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.store = JobStore(self.tmp)
        self.store.set_pref("download_root", os.path.join(self.tmp, "downloads"))
        self.host = make_host(scheduler=self.scheduler, concurrency_mode=MODE_RUNNER)
        self.store.add_host(self.host)
        self.service = JobService(self.store)
        self.service.pool = SyncPool()
        self.service.poller.pool = SyncPool()
        self.transport = FakeTransport(self.host)
        self.service.transport_for = lambda host: self.transport
        self.addCleanup(self.service.shutdown)
        self.first = Job(
            id="a",
            name="first",
            host_id=self.host.id,
            state=STATE_RUNNING,
            remote_job_id=entry_name(1, "a", self.suffix),
            submitted_at=1.0,
        )
        self.second = Job(
            id="b",
            name="second",
            host_id=self.host.id,
            state=STATE_PENDING,
            remote_job_id=entry_name(2, "b", self.suffix),
            after_job_id="a",
            submitted_at=2.0,
        )
        for job in (self.first, self.second):
            self.store.add_job(job)

    def index_of(self, entry: str, word: str) -> int:
        for index, command in enumerate(self.transport.commands):
            if entry in command and word in command:
                return index
        self.fail(f"no command with {entry} and {word}: {self.transport.commands}")

    def test_the_dependent_is_released_before_its_predecessor_is_cancelled(self):
        self.service.cancel(self.first)

        released = self.index_of(self.second.remote_job_id, "after_any")
        cancelled = self.index_of(self.first.remote_job_id, "done")
        self.assertLess(released, cancelled)
        self.assertTrue(self.second.chain_any)


class TestOnWindows(CancelOrderCase):
    scheduler = SCHEDULER_WINDOWS
    suffix = ".ps1"


if __name__ == "__main__":
    unittest.main()
