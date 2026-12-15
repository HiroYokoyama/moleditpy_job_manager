"""The OpenSSH ControlMaster socket has to fit a unix socket address."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from unittest.mock import patch

from job_manager.models import (
    BACKEND_OPENSSH,
    SCHEDULER_SHELL,
    HostProfile,
)
from job_manager.transport import openssh
from job_manager.transport.openssh import OpenSSHTransport

#: macOS's per-user temp directory, the one a mkdtemp() lands in there.
MACOS_TEMP = "/var/folders/7k/5r3hxkld0qs4f3m3pv1z2j9w0000gn/T"

#: struct sockaddr_un.sun_path on macOS and the BSDs.
SUN_PATH_MAX = 104


def host(**overrides) -> HostProfile:
    fields = dict(
        name="myhost",
        hostname="login.cluster.example.org",
        username="user01",
        backend=BACKEND_OPENSSH,
        scheduler=SCHEDULER_SHELL,
        load_profile=False,
    )
    fields.update(overrides)
    return HostProfile(**fields)


@unittest.skipUnless(openssh.SUPPORTS_MULTIPLEXING, "no ControlMaster on this platform")
class TestControlPathFitsAUnixSocket(unittest.TestCase):
    def setUp(self):
        self.made = []
        real = tempfile.mkdtemp

        def mkdtemp(*args, **kwargs):
            path = real(*args, **kwargs)
            self.made.append(path)
            return path

        patcher = patch.object(openssh.tempfile, "mkdtemp", side_effect=mkdtemp)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(lambda: [shutil.rmtree(p, ignore_errors=True) for p in self.made])

    def expanded_length(self, transport) -> int:
        path = transport._control_path()
        # %C expands to a 40-character SHA1 hex digest.
        return len(path.replace("%C", "c" * 40).encode())

    def test_the_socket_name_does_not_grow_with_the_destination(self):
        transport = OpenSSHTransport(host())
        self.assertTrue(transport._control_path().endswith("cm-%C"))
        self.assertNotIn("%h", transport._control_path())

    def test_a_long_temp_directory_is_not_used_for_the_socket(self):
        transport = OpenSSHTransport(host())
        with patch.object(openssh.tempfile, "gettempdir", return_value=MACOS_TEMP):
            length = self.expanded_length(transport)
        self.assertLess(length, SUN_PATH_MAX)
        self.assertFalse(transport._control_dir.startswith(MACOS_TEMP))

    def test_close_addresses_the_same_socket(self):
        transport = OpenSSHTransport(host())
        opened = transport._control_path()
        with patch.object(openssh.subprocess, "run") as run:
            transport.close()
        self.assertIn(f"ControlPath={opened}", run.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
