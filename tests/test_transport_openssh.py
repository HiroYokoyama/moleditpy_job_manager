import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from job_manager.transport import create_transport, openssh
from job_manager.transport.base import CommandResult, HostKeyRejected, TransportError
from job_manager.transport.openssh import OpenSSHTransport

from .fakes import make_host


class _Completed:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class OpenSSHTestCase(unittest.TestCase):
    def setUp(self):
        self.host = make_host()
        self.transport = OpenSSHTransport(self.host)

    def run_with(self, *args, completed=None, side_effect=None, method="run"):
        # A download runs through a loop of its own; see _run_while_growing.
        with (
            patch("subprocess.run") as mocked,
            patch(
                "job_manager.transport.openssh._run_while_growing",
                side_effect=lambda argv, timeout, path, options: mocked(
                    argv, timeout=timeout, **options
                ),
            ),
        ):
            if side_effect is not None:
                mocked.side_effect = side_effect
            else:
                mocked.return_value = completed or _Completed()
            result = getattr(self.transport, method)(*args)
        self.argv = mocked.call_args[0][0] if mocked.call_args else []
        self.kwargs = mocked.call_args[1] if mocked.call_args else {}
        return result


class TestArgumentAssembly(OpenSSHTestCase):
    def test_batch_mode_is_always_set(self):
        self.run_with("echo hi", method="run")
        self.assertIn("BatchMode=yes", self.argv)

    def test_target_and_command(self):
        self.run_with("echo hi", method="run")
        self.assertIn("tester@login.example.org", self.argv)
        self.assertEqual(self.argv[-1], "echo hi")
        self.assertEqual(self.argv[-2], "--")

    def test_default_port_is_not_passed(self):
        self.run_with("x", method="run")
        self.assertNotIn("-p", self.argv)

    def test_custom_port_uses_lowercase_p_for_ssh(self):
        self.transport = OpenSSHTransport(make_host(port=2222))
        self.run_with("x", method="run")
        self.assertIn("-p", self.argv)
        self.assertIn("2222", self.argv)

    def test_identity_file_forces_identities_only(self):
        self.transport = OpenSSHTransport(make_host(key_path="/keys/id_ed25519"))
        self.run_with("x", method="run")
        self.assertIn("/keys/id_ed25519", self.argv)
        self.assertIn("IdentitiesOnly=yes", self.argv)

    def test_jump_host(self):
        self.transport = OpenSSHTransport(make_host(jump_host="me@bastion"))
        self.run_with("x", method="run")
        self.assertIn("-J", self.argv)
        self.assertIn("me@bastion", self.argv)

    def test_extra_options_are_forwarded(self):
        self.transport = OpenSSHTransport(make_host(ssh_options=["ServerAliveInterval=30", " "]))
        self.run_with("x", method="run")
        self.assertIn("ServerAliveInterval=30", self.argv)

    def test_connect_timeout_from_the_profile(self):
        self.transport = OpenSSHTransport(make_host(connect_timeout=42))
        self.run_with("x", method="run")
        self.assertIn("ConnectTimeout=42", self.argv)

    def test_login_commands_are_prepended(self):
        self.transport = OpenSSHTransport(make_host(login_commands=["source /etc/profile"]))
        self.run_with("squeue", method="run")
        self.assertEqual(self.argv[-1], "source /etc/profile\nsqueue")

    def test_scp_uses_capital_p_for_the_port(self):
        self.transport = OpenSSHTransport(make_host(port=2222))
        with tempfile.NamedTemporaryFile(delete=False) as handle:
            local = handle.name
        self.run_with(local, "/remote/x", method="upload")
        self.assertIn("-P", self.argv)
        self.assertNotIn("-p", self.argv)
        os.unlink(local)


class TestExecution(OpenSSHTestCase):
    def test_successful_command(self):
        result = self.run_with("x", completed=_Completed(0, "out", ""), method="run")
        self.assertIsInstance(result, CommandResult)
        self.assertTrue(result.ok)
        self.assertEqual(result.stdout, "out")

    def test_nonzero_exit_is_returned_not_raised(self):
        result = self.run_with("x", completed=_Completed(3, "", "boom"), method="run")
        self.assertEqual(result.rc, 3)
        self.assertFalse(result.ok)

    def test_missing_ssh_binary_is_explained(self):
        with self.assertRaises(TransportError) as caught:
            self.run_with("x", side_effect=FileNotFoundError(), method="run")
        self.assertIn("paramiko", str(caught.exception))

    def test_timeout_is_reported(self):
        error = subprocess.TimeoutExpired(cmd="ssh", timeout=5)
        with self.assertRaises(TransportError) as caught:
            self.run_with("x", side_effect=error, method="run")
        self.assertIn("timed out", str(caught.exception))

    def test_unknown_host_key_raises_a_dedicated_error(self):
        completed = _Completed(255, "", "Host key verification failed.")
        with self.assertRaises(HostKeyRejected):
            self.run_with("x", completed=completed, method="run")

    def test_password_prompt_failure_points_at_the_other_backend(self):
        completed = _Completed(255, "", "Permission denied (publickey,password).")
        with self.assertRaises(TransportError) as caught:
            self.run_with("x", completed=completed, method="run")
        self.assertIn("paramiko", str(caught.exception))

    def test_generic_255_is_not_swallowed_as_success(self):
        result = self.run_with(
            "x", completed=_Completed(255, "", "kex_exchange failed"), method="run"
        )
        self.assertEqual(result.rc, 255)


class TestTransfers(OpenSSHTestCase):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.mkdtemp(prefix="scp_")
        self.local = os.path.join(self.tmp, "a.inp")
        with open(self.local, "w", encoding="utf-8") as handle:
            handle.write("x")

    def test_upload_builds_a_host_spec(self):
        self.run_with(self.local, "/remote/a.inp", method="upload")
        self.assertIn("tester@login.example.org:/remote/a.inp", self.argv)

    def test_upload_quotes_a_path_with_spaces(self):
        self.run_with(self.local, "/remote/dir with space/a.inp", method="upload")
        spec = [a for a in self.argv if a.startswith("tester@")][0]
        self.assertIn("'", spec)

    def test_upload_keeps_a_tilde_expandable(self):
        self.run_with(self.local, "~/jobs/a.inp", method="upload")
        spec = [a for a in self.argv if a.startswith("tester@")][0]
        self.assertTrue(spec.endswith(":~/jobs/a.inp"))

    def test_upload_failure_raises(self):
        with self.assertRaises(TransportError):
            self.run_with(
                self.local, "/r/a", completed=_Completed(1, "", "No such file"), method="upload"
            )

    def test_an_upload_gets_time_for_its_size(self):
        with patch("job_manager.transport.openssh._size", return_value=10**9):
            self.run_with("/local/mol.gbw", "/remote/mol.gbw", method="upload")
        self.assertGreaterEqual(self.kwargs["timeout"], 10_000)

    def _download_process(self, script, path):
        return openssh._run_while_growing([sys.executable, "-c", script, path], 1, path, {})

    def test_a_growing_download_is_not_stopped(self):
        path = os.path.join(tempfile.mkdtemp(prefix="scp_"), "b.out")
        self.addCleanup(shutil.rmtree, os.path.dirname(path), ignore_errors=True)
        script = (
            "import sys, time\n"
            "with open(sys.argv[1], 'wb', buffering=0) as handle:\n"
            "    for _ in range(12):\n"
            "        handle.write(b'x')\n"
            "        time.sleep(0.25)\n"
        )
        self.assertEqual(self._download_process(script, path).returncode, 0)
        self.assertEqual(os.path.getsize(path), 12)

    def test_a_stalled_download_is_stopped(self):
        path = os.path.join(tempfile.gettempdir(), "never_written_by_scp")
        with self.assertRaises(subprocess.TimeoutExpired):
            self._download_process("import time; time.sleep(60)", path)

    def test_download_creates_the_local_directory(self):
        target = os.path.join(self.tmp, "deep", "b.out")
        self.run_with("/remote/b.out", target, method="download")
        self.assertTrue(os.path.isdir(os.path.dirname(target)))

    def test_download_failure_raises(self):
        target = os.path.join(self.tmp, "b.out")
        with self.assertRaises(TransportError):
            self.run_with(
                "/r/b", target, completed=_Completed(1, "", "not found"), method="download"
            )


class TestMultiplexing(OpenSSHTestCase):
    def test_control_master_only_off_windows(self):
        with patch("job_manager.transport.openssh.SUPPORTS_MULTIPLEXING", True):
            transport = OpenSSHTransport(self.host)
            self.assertIsNotNone(transport._control_path())
        with patch("job_manager.transport.openssh.SUPPORTS_MULTIPLEXING", False):
            transport = OpenSSHTransport(self.host)
            self.assertIsNone(transport._control_path())

    def test_close_is_safe_without_a_connection(self):
        with patch("job_manager.transport.openssh.SUPPORTS_MULTIPLEXING", False):
            OpenSSHTransport(self.host).close()

    def test_close_tears_down_the_master(self):
        with patch("job_manager.transport.openssh.SUPPORTS_MULTIPLEXING", True):
            transport = OpenSSHTransport(self.host)
            transport._control_path()
            with patch("subprocess.run") as mocked:
                transport.close()
            self.assertIn("-O", mocked.call_args[0][0])
        self.assertIsNone(transport._control_dir)

    def test_closing_twice_does_nothing_the_second_time(self):
        # close() used to ask for the control path, which *creates* the
        # directory when there is none -- so a second close made a temp dir and
        # spawned an ssh only to tear both down again.
        with patch("job_manager.transport.openssh.SUPPORTS_MULTIPLEXING", True):
            transport = OpenSSHTransport(self.host)
            transport._control_path()
            with patch("subprocess.run"):
                transport.close()
            with patch("subprocess.run") as mocked:
                transport.close()
            mocked.assert_not_called()
        self.assertIsNone(transport._control_dir)

    def test_closing_an_unused_transport_spawns_nothing(self):
        with patch("job_manager.transport.openssh.SUPPORTS_MULTIPLEXING", True):
            with patch("subprocess.run") as mocked:
                OpenSSHTransport(self.host).close()
            mocked.assert_not_called()


class TestTestConnection(OpenSSHTestCase):
    def test_returns_the_remote_hostname(self):
        result = self.run_with(
            completed=_Completed(0, "moleditpy_ok\nnode01.cluster\n"),
            method="test_connection",
        )
        self.assertEqual(result, "node01.cluster")

    def test_failure_raises(self):
        with self.assertRaises(TransportError):
            self.run_with(completed=_Completed(1, "", "denied"), method="test_connection")


class TestFactory(unittest.TestCase):
    def test_openssh_is_the_default(self):
        self.assertIsInstance(create_transport(make_host()), OpenSSHTransport)

    def test_unknown_backend_falls_back_to_openssh(self):
        self.assertIsInstance(
            create_transport(make_host(backend="carrier-pigeon")), OpenSSHTransport
        )


class TestProtocolSpecificPaths(unittest.TestCase):
    def test_legacy_download_quotes_parents_without_quoting_the_basename(self):
        import shlex

        transport = OpenSSHTransport(make_host())
        transport._scp_sftp = False
        for path in [
            "/remote/dir with space/result.out",
            "/remote/dir's data/a';$(touch injected)[1]*?.out",
            "~/job results/result.out",
            "/result.out",
            "result.out",
        ]:
            with self.subTest(path=path):
                spec = transport._remote_spec(path, download=True).split(":", 1)[1]
                # The shell sees exactly one literal argument, while the
                # basename has no enclosing quotes left for scp's fnmatch.
                expected = "./" + path if "/" not in path else path
                self.assertEqual(shlex.split(spec), [expected])
                self.assertFalse(spec.endswith("'"))
                self.assertNotIn("-T", transport._scp_argv("src", "dst"))

    def test_modern_sftp_keeps_spaces_and_shell_characters_literal(self):
        transport = OpenSSHTransport(make_host())
        transport._scp_sftp = True
        path = "/remote/dir with space/a';$file.inp"
        self.assertEqual(transport._remote_spec(path), f"{transport.host.target}:{path}")
        self.assertEqual(
            transport._remote_spec("~/jobs/a.inp"), f"{transport.host.target}:~/jobs/a.inp"
        )

    def test_sftp_download_escapes_glob_characters(self):
        transport = OpenSSHTransport(make_host())
        transport._scp_sftp = True
        self.assertTrue(
            transport._remote_spec("/remote/a[1]*?.out", download=True).endswith(
                r"/remote/a\[1\]\*\?.out"
            )
        )

    def test_version_detection_is_cached_and_understands_windows(self):
        from unittest.mock import Mock

        for version, modern in [
            ("OpenSSH_8.9p1", False),
            ("OpenSSH_9.0p1", True),
            ("OpenSSH_for_Windows_9.5p1", True),
        ]:
            transport = OpenSSHTransport(make_host())
            with patch(
                "job_manager.transport.openssh.subprocess.run",
                return_value=Mock(stdout="", stderr=version),
            ) as run:
                self.assertEqual(transport._scp_uses_sftp(), modern)
                self.assertEqual(transport._scp_uses_sftp(), modern)
                self.assertEqual(run.call_count, 1)


class TestCloseWhenTheMasterCannotBeReached(unittest.TestCase):
    def test_a_failing_exit_request_still_removes_the_control_directory(self):
        host = make_host()
        with patch("job_manager.transport.openssh.SUPPORTS_MULTIPLEXING", True):
            transport = OpenSSHTransport(host)
            control = transport._control_path() and transport._control_dir
            with patch("subprocess.run", side_effect=OSError("ssh is gone")):
                transport.close()
        self.assertIsNone(transport._control_dir)
        self.assertFalse(os.path.isdir(control))


if __name__ == "__main__":
    unittest.main()
