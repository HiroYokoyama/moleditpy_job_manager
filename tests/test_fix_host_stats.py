"""The uptime fallback reads a load average whatever the host's locale."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import unittest

from job_manager import host_stats

BASH = shutil.which("bash")

#: Prints what a German-locale macOS uptime prints, unless asked for the C locale.
FAKE_UPTIME = """#!/bin/sh
if [ "$LC_ALL" = C ]; then
  echo "10:00  up 3 days, 2 users, load averages: 1.23 1.45 1.67"
else
  echo "10:00  up 3 days, 2 users, load averages: 1,23 1,45 1,67"
fi
"""


@unittest.skipUnless(BASH, "no bash available")
class TestADecimalCommaLocale(unittest.TestCase):
    def test_the_fallback_reads_one_point_two_three(self):
        line = re.search(r"echo loadavg=\$\([^;]*uptime[^;]*\); ", host_stats.POSIX_COMMAND).group(
            0
        )
        tmp = tempfile.mkdtemp(prefix="fix_uptime_")
        self.addCleanup(shutil.rmtree, tmp, True)
        fake = os.path.join(tmp, "uptime")
        with open(fake, "w", encoding="utf-8") as handle:
            handle.write(FAKE_UPTIME)
        os.chmod(fake, 0o755)
        env = dict(
            os.environ, PATH=tmp + os.pathsep + os.environ.get("PATH", ""), LC_ALL="de_DE.UTF-8"
        )
        out = subprocess.run(
            [BASH, "-c", line], capture_output=True, text=True, env=env, check=True
        ).stdout
        self.assertIn("loadavg=1.23 1.45 1.67", out)
        self.assertAlmostEqual(host_stats.parse(out).load[0], 1.23)


if __name__ == "__main__":
    unittest.main()
