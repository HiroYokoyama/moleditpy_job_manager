"""Cancelling a job the built-in modes know only by its pid.

A job that ended since the last poll leaves its pid free, and the system may
already have given it to an unrelated process -- which the kill then took
down. Where it had not, kill and taskkill failed on the missing process and
the user was told "Cancel failed" for a job that was simply over.
"""

import os
import shutil
import tempfile
import unittest
import unittest.mock

import pytest

from job_manager import runner
from job_manager.models import (
    MODE_LANES,
    SCHEDULER_SHELL,
    SCHEDULER_WINDOWS,
    STATE_CANCELLED,
    STATE_RUNNING,
    Job,
)
from job_manager.transport.base import CommandResult, TransportError

from .fakes import FakeTransport, make_host

MARK = "@@MOLEDITPY@@"


def running_job():
    return Job(
        id="j1",
        name="mol",
        host_id="host1",
        state=STATE_RUNNING,
        remote_job_id="4321",
        remote_dir="/w/mol",
    )


class TestCancelByPid(unittest.TestCase):
    def transport(self, scheduler, sentinel):
        host = make_host(scheduler=scheduler)
        transport = FakeTransport(host).when(MARK, stdout=f"{MARK}\n{sentinel}\n")
        return host, transport

    def test_a_job_that_already_finished_is_not_killed(self):
        for scheduler, word in ((SCHEDULER_SHELL, "kill"), (SCHEDULER_WINDOWS, "taskkill")):
            with self.subTest(scheduler=scheduler):
                host, transport = self.transport(scheduler, "0")

                self.assertFalse(runner.cancel_job(transport, host, running_job()))

                self.assertFalse(any(word in command for command in transport.commands))

    def test_a_running_job_is_killed(self):
        host, transport = self.transport(SCHEDULER_SHELL, "MISSING")

        self.assertTrue(runner.cancel_job(transport, host, running_job()))

        self.assertTrue(transport.ran("kill"))

    def test_a_process_already_gone_is_not_a_failure(self):
        cases = (
            (SCHEDULER_SHELL, "kill", "bash: line 1: kill: (4321) - No such process"),
            (SCHEDULER_WINDOWS, "taskkill", 'ERROR: The process "4321" not found.'),
        )
        for scheduler, word, said in cases:
            with self.subTest(scheduler=scheduler):
                host, transport = self.transport(scheduler, "MISSING")
                transport.rules.insert(0, (word, CommandResult(1, "", said)))

                self.assertTrue(runner.cancel_job(transport, host, running_job()))

    def test_another_failure_is_still_reported(self):
        host, transport = self.transport(SCHEDULER_SHELL, "MISSING")
        transport.rules.insert(0, ("kill", CommandResult(1, "", "Operation not permitted")))

        with self.assertRaises(TransportError):
            runner.cancel_job(transport, host, running_job())


class TestTheServiceLeavesAFinishedJobToThePoll(unittest.TestCase):
    def setUp(self):
        pytest.importorskip("PySide6.QtCore", reason="PySide6 is not installed")
        from job_manager.service import JobService
        from job_manager.store import JobStore

        from .test_poller import SyncPool

        self.tmp = tempfile.mkdtemp(prefix="cancel_pid_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.store = JobStore(self.tmp)
        self.store.set_pref("download_root", os.path.join(self.tmp, "downloads"))
        self.host = make_host(scheduler=SCHEDULER_SHELL, concurrency_mode=MODE_LANES)
        self.store.add_host(self.host)
        self.service = JobService(self.store)
        self.service.pool = SyncPool()
        self.service.poller.pool = SyncPool()
        self.addCleanup(self.service.shutdown)
        self.transport = FakeTransport(self.host).when(MARK, stdout=f"{MARK}\n0\n")
        self.service.transport_for = lambda host: self.transport

    def test_it_is_not_marked_cancelled(self):
        job = running_job()
        job.host_id = self.host.id
        self.store.add_job(job)
        errors, messages = [], []
        self.service.error.connect(errors.append)
        self.service.message.connect(messages.append)

        with unittest.mock.patch.object(self.service.poller, "prime") as primed:
            self.service.cancel(job)

        self.assertNotEqual(job.state, STATE_CANCELLED)
        self.assertEqual(errors, [])
        self.assertTrue(any("already finished" in message for message in messages))
        primed.assert_called_once_with(self.host.id)


if __name__ == "__main__":
    unittest.main()
