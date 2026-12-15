"""A helper-queue job in done/ with no exit code anywhere ends as LOST.

Killed with the machine, killed outright, or dequeued by a cancel from another
Job Manager: the entry sits in done/ and neither the wrapper nor the helper
wrote an exit code. The poll looked again before calling it LOST, found it in
done/ again, and dropped the update to wait for evidence that would never come
-- every poll, so the job stayed RUNNING for ever, and a recheck reported it
RUNNING too.
"""

import unittest

from job_manager.models import STATE_LOST, STATE_PENDING, STATE_RUNNING, Job
from job_manager.runner import poll_runner, recheck_job

from .fakes import FakeTransport, make_host

ENTRY = "job_0001_child.sh"


def host_with_a_dead_job():
    host = make_host(scheduler="shell", concurrency_mode="runner")
    transport = FakeTransport(host)
    transport.when("for d in held queue running done", stdout=f"done {ENTRY}\n")
    transport.when("@@MOLEDITPY@@", stdout="@@MOLEDITPY@@\nMISSING\n@@MOLEDITPY@@\nMISSING\n")
    return host, transport


class TestADeadHelperJob(unittest.TestCase):
    def job(self, state):
        return Job(
            id="child", host_id="host1", state=state, remote_job_id=ENTRY, remote_dir="/w/child"
        )

    def test_seen_in_done_twice_it_is_lost(self):
        host, transport = host_with_a_dead_job()
        for state in (STATE_RUNNING, STATE_PENDING):
            with self.subTest(state=state):
                self.assertEqual(
                    poll_runner(transport, host, [self.job(state)]), {"child": STATE_LOST}
                )

    def test_a_recheck_does_not_call_it_running(self):
        host, transport = host_with_a_dead_job()

        answer = recheck_job(transport, host, self.job(STATE_LOST))

        self.assertEqual(answer["state"], STATE_LOST)


if __name__ == "__main__":
    unittest.main()
