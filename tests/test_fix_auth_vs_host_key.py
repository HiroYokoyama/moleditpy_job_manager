"""An authentication failure is not a host-key problem because ssh mentioned known_hosts."""

from __future__ import annotations

import subprocess
import unittest
from unittest.mock import Mock, patch

from job_manager.transport.base import (
    HOST_KEY_PROBLEM_CHANGED,
    HOST_KEY_PROBLEM_UNKNOWN,
    HostKeyRejected,
    TransportError,
    host_key_problem,
)
from job_manager.transport.openssh import OpenSSHTransport

from .fakes import make_host

# CheckHostIP: the host's own key matched, the address's did not, and ssh went on.
IP_WARNING = (
    "Warning: the ED25519 host key for 'myhost' differs from the key for the IP "
    "address '192.0.2.7'\n"
    "Offending key for IP in /home/user01/.ssh/known_hosts:5\n"
    "Matching host key in /home/user01/.ssh/known_hosts:9\n"
)
READ_ONLY = (
    "Warning: Failed to add the host to the list of known hosts (/home/user01/.ssh/known_hosts).\n"
)
DENIED = "user01@myhost: Permission denied (publickey).\n"


class TestClassification(unittest.TestCase):
    def test_an_address_warning_before_a_denial_is_no_changed_key(self):
        self.assertEqual(host_key_problem(IP_WARNING + DENIED), "")

    def test_an_unwritable_known_hosts_before_a_denial_offers_no_trust(self):
        self.assertEqual(host_key_problem(READ_ONLY + DENIED), "")

    def test_real_refusals_are_still_told_apart(self):
        changed = (
            "@    WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!     @\n"
            "Offending ED25519 key in /home/user01/.ssh/known_hosts:12\n"
            "Host key verification failed.\n"
        )
        self.assertEqual(host_key_problem(changed), HOST_KEY_PROBLEM_CHANGED)
        unknown = "No ED25519 host key is known for myhost.\nHost key verification failed.\n"
        self.assertEqual(host_key_problem(unknown), HOST_KEY_PROBLEM_UNKNOWN)


class TestOpenSSH(unittest.TestCase):
    def spawn(self, stderr: str):
        transport = OpenSSHTransport(make_host(), ssh_exe="ssh", scp_exe="scp")
        done = Mock(spec=subprocess.CompletedProcess, returncode=255, stdout="", stderr=stderr)
        with patch("job_manager.transport.openssh.subprocess.run", return_value=done):
            return transport._spawn(["ssh"], 5, "remote command")

    def test_a_denial_after_a_known_hosts_warning_is_an_authentication_failure(self):
        for warning in (IP_WARNING, READ_ONLY):
            with self.subTest(warning=warning.splitlines()[0]):
                with self.assertRaises(TransportError) as caught:
                    self.spawn(warning + DENIED)
                self.assertNotIsInstance(caught.exception, HostKeyRejected)
                self.assertIn("authentication failed", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
