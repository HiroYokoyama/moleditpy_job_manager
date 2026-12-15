"""Sweeps over many jobs stay within what the host's command line accepts.

A Windows host is sent every command as ``powershell -EncodedCommand`` base64,
nearly three times the length of the source, and OpenSSH hands it to cmd.exe,
which refuses anything past 8191 characters. Reading every finished job's
exit-code file in one command failed once about ten jobs had ended while the
application was closed -- and failed again on every poll, since the same jobs
were read each time.
"""

from __future__ import annotations

import re
import unittest
from typing import Dict

from job_manager import dialect, remote_runner
from job_manager.models import BACKEND_OPENSSH, SCHEDULER_WINDOWS, STATE_RUNNING, Job
from job_manager.remote_paths import join
from job_manager.runner import _read_sentinels, find_job_records, poll_runner, sentinel_for
from job_manager.transport.base import CommandResult

from .fakes import FakeTransport, make_host

#: What cmd.exe accepts, the tightest of the shells in the way.
CMD_EXE_LIMIT = 8191

_READ = re.compile(r"Get-Content -LiteralPath '((?:[^']|'')*)'")


class FilesOnAHost(FakeTransport):
    """Answers the PowerShell file sweep from a dict, and keeps what it was sent."""

    def __init__(self, host, files: Dict[str, str]) -> None:
        super().__init__(host)
        self.files = files

    def run(self, cmd, timeout=None):
        self.commands.append(cmd)
        if "Get-Content -LiteralPath" not in cmd or "Write-Output" not in cmd:
            return super().run(cmd, timeout)
        mark = re.search(r"Write-Output '([^']*)'", cmd).group(1)
        out = []
        for match in _READ.finditer(cmd):
            path = match.group(1).replace("''", "'")
            out += [mark, self.files.get(path, dialect.MISSING)]
        return CommandResult(0, "\n".join(out) + "\n", "")


def windows_host():
    return make_host(
        scheduler=SCHEDULER_WINDOWS,
        backend=BACKEND_OPENSSH,
        remote_root="C:/Users/user01/moleditpy_jobs",
    )


class TestSweepsFitOnACommandLine(unittest.TestCase):
    def setUp(self):
        self.host = windows_host()

    def jobs(self, count: int):
        jobs = []
        for index in range(count):
            job = Job(name=f"benzene_opt_{index:03d}", host_id=self.host.id)
            job.remote_dir = f"C:/Users/user01/moleditpy_jobs/benzene_opt_{index:03d}_a1b2c3d4"
            job.remote_job_id = remote_runner.entry_name(index + 1, job.id, ".ps1")
            job.state = STATE_RUNNING
            jobs.append(job)
        return jobs

    def assert_every_command_fits(self, transport):
        self.assertTrue(transport.commands)
        for command in transport.commands:
            wire = dialect.wrap_remote(self.host, command)
            self.assertLessEqual(len(wire), CMD_EXE_LIMIT, command[:200])

    def test_reading_forty_sentinels_is_split_and_keeps_its_order(self):
        jobs = self.jobs(40)
        files = {}
        for index, job in enumerate(jobs):
            files[join(job.remote_dir, sentinel_for(job))] = str(index % 3)
        transport = FilesOnAHost(self.host, files)

        outcomes = _read_sentinels(transport, jobs)

        self.assert_every_command_fits(transport)
        self.assertGreater(len(transport.commands), 1)
        self.assertEqual([job.rc for job in jobs], [index % 3 for index in range(40)])
        self.assertEqual(outcomes[0], "DONE")
        self.assertEqual(outcomes[1], "FAILED")

    def test_a_poll_with_many_finished_helper_jobs_fits(self):
        jobs = self.jobs(25)
        directory = remote_runner.runner_dir("C:/Users/user01/moleditpy_jobs")
        listing = "\n".join(f"done {job.remote_job_id}" for job in jobs)
        files = {}
        for job in jobs:
            files[join(directory, "status", job.remote_job_id)] = "0"
        transport = FilesOnAHost(self.host, files)
        transport.when("'held','queue','running','done'", stdout=listing)

        updates = poll_runner(transport, self.host, jobs)

        self.assert_every_command_fits(transport)
        self.assertEqual(set(updates.values()), {"DONE"})
        self.assertEqual(len(updates), 25)

    def test_restoring_records_from_a_full_root_fits(self):
        names = [
            f"job_{index:03d}_a1b2c3d4/.moleditpy_job_{index:03d}.json" for index in range(120)
        ]
        root = "C:/Users/user01/moleditpy_jobs"
        files = {f"{root}/{name}": "{}" for name in names}
        transport = FilesOnAHost(self.host, files)
        transport.when("-Filter", stdout="\n".join(names))

        find_job_records(transport, self.host)

        reads = [command for command in transport.commands if "Get-Content" in command]
        self.assertEqual(sum(len(_READ.findall(command)) for command in reads), 120)
        self.assert_every_command_fits(transport)


class TestAPosixHostIsNotSplitNeedlessly(unittest.TestCase):
    def test_a_sweep_of_forty_sentinels_is_still_one_command(self):
        host = make_host(scheduler="shell")
        transport = FakeTransport(host)
        jobs = []
        for index in range(40):
            job = Job(name=f"job{index}", host_id=host.id)
            job.remote_dir = f"~/moleditpy_jobs/job{index}"
            jobs.append(job)

        _read_sentinels(transport, jobs)

        self.assertEqual(len(transport.commands), 1)


if __name__ == "__main__":
    unittest.main()
