"""The runner harnesses' teardown must really stop a job the runner started."""

import os
import shutil
import subprocess
import tempfile
import time
import unittest

from .bash_support import find_bash
from .runner_support import kill_dispatched_jobs

BASH = find_bash()
SETSID = shutil.which("setsid")


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    # A zombie still answers signal 0; it has nonetheless stopped.
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii") as handle:
            return handle.read().split(") ", 1)[1][:1] != "Z"
    except OSError:
        return True


@unittest.skipUnless(BASH and SETSID and os.name == "posix", "needs bash and setsid")
class TestADispatchedJobIsStopped(unittest.TestCase):
    """Started the way the runner starts one: its own group, TERM trapped."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="runner_support_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        os.makedirs(os.path.join(self.tmp, "pids"))
        child_file = os.path.join(self.tmp, "child")
        self.job = subprocess.Popen(
            [
                SETSID,
                BASH,
                "-c",
                f"trap 'exit 143' TERM; sleep 60 & echo $! > '{child_file}'; wait",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(self._reap)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if os.path.exists(child_file) and os.path.getsize(child_file):
                break
            time.sleep(0.02)
        with open(child_file, encoding="ascii") as handle:
            self.payload = int(handle.read().strip())
        with open(os.path.join(self.tmp, "pids", "job_0001_x.sh"), "w", encoding="ascii") as handle:
            handle.write(f"{self.job.pid}\n")

    def _reap(self):
        for pid in (self.job.pid, self.payload):
            try:
                os.kill(pid, 9)
            except OSError:
                continue
        self.job.wait(10)

    def _gone(self, pid: int) -> bool:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            self.job.poll()
            if not _alive(pid):
                return True
            time.sleep(0.02)
        return False

    def test_through_bash_the_payload_goes_too(self):
        self.assertEqual(kill_dispatched_jobs(self.tmp, shell=BASH), 1)

        self.assertTrue(self._gone(self.payload))
        self.assertTrue(self._gone(self.job.pid))

    def test_without_a_shell_the_payload_goes_too(self):
        self.assertEqual(kill_dispatched_jobs(self.tmp), 1)

        self.assertTrue(self._gone(self.payload))
        self.assertTrue(self._gone(self.job.pid))


if __name__ == "__main__":
    unittest.main()
