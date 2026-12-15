"""wsl.exe writes its own messages in UTF-16 unless told otherwise."""

from __future__ import annotations

import unittest
from unittest.mock import Mock, patch

from job_manager.models import BACKEND_WSL, SCHEDULER_SHELL, HostProfile
from job_manager.transport import wsl
from job_manager.transport.base import TransportError
from job_manager.transport.wsl import NO_DISTRO_HINT, WSLTransport, list_distributions

NO_DISTRO = "Windows Subsystem for Linux has no installed distributions.\r\n"


def _transport() -> WSLTransport:
    host = HostProfile(
        name="wsl",
        backend=BACKEND_WSL,
        scheduler=SCHEDULER_SHELL,
        remote_root="/home/user01/jobs",
        load_profile=False,
    )
    return WSLTransport(host, exe="wsl.exe")


class TestMessages(unittest.TestCase):
    def test_wsl_is_asked_for_utf8(self):
        done = Mock(returncode=0, stdout="", stderr="")
        with patch.object(wsl.subprocess, "run", return_value=done) as run:
            _transport().run("echo hi")
        self.assertEqual(run.call_args.kwargs["env"].get("WSL_UTF8"), "1")

    def test_a_utf16_no_distribution_message_is_recognised(self):
        # What an older wsl.exe writes, read back as UTF-8.
        garbled = NO_DISTRO.encode("utf-16-le").decode("utf-8", errors="replace")
        failed = Mock(returncode=4294967295, stdout="", stderr=garbled)
        with patch.object(wsl.subprocess, "run", return_value=failed):
            with self.assertRaises(TransportError) as caught:
                _transport().run("echo hi")
        self.assertEqual(str(caught.exception), NO_DISTRO_HINT)


class TestListing(unittest.TestCase):
    def listed(self, raw: bytes):
        with (
            patch.object(wsl, "find_wsl", return_value="wsl.exe"),
            patch.object(wsl.subprocess, "run", return_value=Mock(stdout=raw)) as run,
        ):
            names = list_distributions()
        self.assertEqual(run.call_args.kwargs["env"].get("WSL_UTF8"), "1")
        return names

    def test_utf8_names_with_an_even_byte_count_are_not_read_as_utf16(self):
        self.assertEqual(self.listed(b"Ubuntu\r\nDebian\r\n"), ["Ubuntu", "Debian"])

    def test_utf16_names_from_an_older_wsl(self):
        raw = "Ubuntu\r\nDebian\r\n".encode("utf-16-le")
        self.assertEqual(self.listed(raw), ["Ubuntu", "Debian"])


if __name__ == "__main__":
    unittest.main()
