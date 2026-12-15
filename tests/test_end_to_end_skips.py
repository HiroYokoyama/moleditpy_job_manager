"""The PowerShell end-to-end classes are skipped for want of Windows, not of bash."""

import unittest

from . import test_force_end_to_end as force
from . import test_runner_end_to_end as runner


class TestThePowerShellClassesStandAlone(unittest.TestCase):
    # unittest's skip decorator marks the class it decorates, and a subclass
    # inherits the mark: a PowerShell class deriving from a bash one was
    # skipped on any Windows machine without a bash, with no sign of it.
    pairs = (
        (runner.TestPowerShellEndToEnd, runner.TestBashEndToEnd, runner.RunnerClaims),
        (force.TestPowerShellForce, force.TestBashForce, force.ForceClaims),
        (force.TestPowerShellHostFiles, force.TestBashHostFiles, force.HostFileClaims),
    )

    def test_no_powershell_class_derives_from_a_bash_one(self):
        for powershell, bash, claims in self.pairs:
            with self.subTest(powershell=powershell.__name__):
                self.assertFalse(issubclass(powershell, bash))
                self.assertTrue(issubclass(powershell, claims))
                self.assertTrue(issubclass(bash, claims))

    def test_both_shells_run_the_same_tests(self):
        for powershell, bash, _ in self.pairs:
            with self.subTest(powershell=powershell.__name__):
                names = unittest.TestLoader().getTestCaseNames
                self.assertEqual(set(names(powershell)), set(names(bash)))


if __name__ == "__main__":
    unittest.main()
