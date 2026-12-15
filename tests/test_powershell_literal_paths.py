"""Everything the PowerShell side writes or removes is named with -LiteralPath.

-Path takes [ and ] as a wildcard. In a job or runner directory such as
C:\\work[1] a Set-Content -Path naming a file that does not exist yet matched
nothing and failed: the exit code was never written and the job read LOST.
"""

import re
import unittest

from job_manager import remote_runner_ps
from job_manager.schedulers import get_scheduler

from .fakes import make_preset

DIRECTORY = "C:\\work[1]\\.moleditpy_runner"
ENTRY = "job_0001_abcdef12.ps1"
_WRITES = re.compile(r"\b(Set-Content|Remove-Item)\b[^;\r\n]*")


def everything_generated():
    yield (
        "wrapper",
        get_scheduler("windows").build_script(
            "job", make_preset(), "in.inp", "job.log", remote_dir="C:\\work[1]\\job"
        ),
    )
    yield (
        "entry",
        remote_runner_ps.build_job_script(
            "C:\\work[1]\\job", "moleditpy_run.ps1", "job.log", entry=ENTRY, directory=DIRECTORY
        ),
    )
    yield "runner", remote_runner_ps.build_runner_script(DIRECTORY)
    yield "setup", remote_runner_ps.setup_command(DIRECTORY, 2, 4, 1000, 1)
    yield "sequence", remote_runner_ps.claim_sequence_command(DIRECTORY)
    yield "version", remote_runner_ps.store_version_command(DIRECTORY, "1.0")
    yield "ensure", remote_runner_ps.ensure_runner_command(DIRECTORY, "run.ps1")
    yield "force", remote_runner_ps.force_command(DIRECTORY, ENTRY)
    yield "release", remote_runner_ps.release_command(DIRECTORY, ENTRY)


class TestLiteralPaths(unittest.TestCase):
    def test_no_write_or_removal_takes_a_wildcard_path(self):
        for name, text in everything_generated():
            for match in _WRITES.finditer(text):
                with self.subTest(name=name, command=match.group(0)[:80]):
                    self.assertIn("-LiteralPath", match.group(0))


if __name__ == "__main__":
    unittest.main()
