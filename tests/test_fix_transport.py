"""What the transports put on the command line, for cases found by reading them."""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest

from job_manager.models import (
    BACKEND_LOCAL,
    BACKEND_OPENSSH,
    SCHEDULER_SHELL,
    HostProfile,
)
from job_manager.transport.local import LocalTransport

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


class TestLocalCopyOfAMissingFile(unittest.TestCase):
    def test_no_target_directory_is_left_behind(self):
        tmp = tempfile.mkdtemp(prefix="local_copy_")
        self.addCleanup(shutil.rmtree, tmp, True)
        transport = LocalTransport(host(backend=BACKEND_LOCAL), shell="/bin/sh")
        target = os.path.join(tmp, "x", "mol.inp")
        from job_manager.transport.base import TransportError

        with self.assertRaises(TransportError):
            transport.upload(os.path.join(tmp, "missing.inp"), target)
        self.assertFalse(os.path.exists(os.path.join(tmp, "x")))


if __name__ == "__main__":
    unittest.main()
