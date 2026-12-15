"""Every PowerShell command is set up to write UTF-8, which is how its output is read."""

from __future__ import annotations

import base64
import unittest
from unittest.mock import patch

from job_manager.models import (
    BACKEND_LOCAL,
    BACKEND_OPENSSH,
    SCHEDULER_SHELL,
    SCHEDULER_WINDOWS,
    HostProfile,
)
from job_manager.transport.base import POWERSHELL_UTF8, CommandResult
from job_manager.transport.local import SHELL_POWERSHELL, LocalTransport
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


class TestPowerShellWritesUTF8(unittest.TestCase):
    def test_an_ssh_windows_host_sets_utf8_output_first(self):
        transport = OpenSSHTransport(host(scheduler=SCHEDULER_WINDOWS))
        with patch.object(
            OpenSSHTransport, "_spawn", return_value=CommandResult(0, "", "")
        ) as spawn:
            transport.run("Get-ChildItem")
        encoded = spawn.call_args.args[0][-1].rsplit(" ", 1)[-1]
        source = base64.b64decode(encoded).decode("utf-16-le")
        self.assertTrue(source.startswith(POWERSHELL_UTF8))
        self.assertTrue(source.endswith("Get-ChildItem"))

    def test_a_posix_host_is_left_alone(self):
        transport = OpenSSHTransport(host())
        with patch.object(
            OpenSSHTransport, "_spawn", return_value=CommandResult(0, "", "")
        ) as spawn:
            transport.run("ls")
        self.assertEqual(spawn.call_args.args[0][-1], "ls")

    def test_the_local_powershell_sets_utf8_output_first(self):
        transport = LocalTransport(
            host(backend=BACKEND_LOCAL, scheduler=SCHEDULER_WINDOWS),
            shell="pwsh",
            kind=SHELL_POWERSHELL,
        )
        with patch("job_manager.transport.local.subprocess.run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = ""
            run.return_value.stderr = ""
            transport.run("Get-ChildItem")
        command = run.call_args.args[0][-1]
        self.assertTrue(command.startswith(POWERSHELL_UTF8))
        self.assertIn("OutputEncoding", command)
        self.assertIn("Get-Content:Encoding", command)

    def test_the_paramiko_backend_sets_utf8_output_first(self):
        from job_manager.transport import paramiko_backend

        transport = paramiko_backend.ParamikoTransport(host(scheduler=SCHEDULER_WINDOWS))
        with patch.object(transport, "_ensure_client") as client:
            client.return_value.exec_command.side_effect = RuntimeError("stop here")
            with self.assertRaises(Exception):
                transport.run("Get-ChildItem")
        sent = client.return_value.exec_command.call_args.args[0]
        source = base64.b64decode(sent.rsplit(" ", 1)[-1]).decode("utf-16-le")
        self.assertTrue(source.startswith(POWERSHELL_UTF8))


if __name__ == "__main__":
    unittest.main()
