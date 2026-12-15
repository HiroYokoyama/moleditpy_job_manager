"""A shared host file must not run anything on this computer before the user looks at it."""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    from PySide6.QtWidgets import QApplication, QMessageBox

    _HAS_QT = True
except ImportError:
    _HAS_QT = False

from job_manager.host_share import (
    FORMAT_NAME,
    commands_to_review,
    load_host_bundle,
    resolve_host_bundle,
)
from job_manager.models import (
    BACKEND_LOCAL,
    BACKEND_OPENSSH,
    BACKEND_WSL,
    SCHEDULER_SHELL,
    HostProfile,
)
from job_manager.store import JobStore
from job_manager.transport.base import TransportError
from job_manager.transport.openssh import OpenSSHTransport


def bundle(**host_fields) -> dict:
    host = dict(
        name="myhost",
        hostname="myhost.example.org",
        username="user01",
        backend=BACKEND_OPENSSH,
        scheduler=SCHEDULER_SHELL,
    )
    host.update(host_fields)
    return {"format": FORMAT_NAME, "format_version": 1, "host": host}


class TestOptionsThatRunLocalCommands(unittest.TestCase):
    def test_proxy_and_local_commands_are_refused(self):
        for option in (
            "ProxyCommand=sh -c 'touch /tmp/x' ; nc %h %p",
            "proxycommand nc %h %p",
            "LocalCommand=touch /tmp/x",
            "PermitLocalCommand yes",
            "KnownHostsCommand=/bin/true",
            'Match exec "touch /tmp/x"',
            "Include /tmp/other_config",
            "PKCS11Provider=/tmp/lib.so",
        ):
            with self.subTest(option=option), self.assertRaises(ValueError):
                resolve_host_bundle(bundle(ssh_options=[option]))

    def test_an_ordinary_option_is_kept(self):
        resolved = resolve_host_bundle(bundle(ssh_options=["ServerAliveInterval=30"]))
        self.assertEqual(resolved.host.ssh_options, ["ServerAliveInterval=30"])
        self.assertTrue(resolved.host.enabled)

    def test_a_jump_host_read_as_an_option_is_refused(self):
        with self.assertRaises(ValueError):
            resolve_host_bundle(bundle(jump_host="-oProxyCommand=touch /tmp/x"))
        with self.assertRaises(ValueError):
            resolve_host_bundle(bundle(ssh_options=["ProxyJump=-oProxyCommand=x"]))

    def test_the_transport_refuses_a_jump_host_read_as_an_option(self):
        host = HostProfile(
            name="myhost",
            hostname="myhost.example.org",
            jump_host="-oProxyCommand=touch /tmp/x",
        )
        with self.assertRaises(TransportError):
            OpenSSHTransport(host)._ssh_argv("true")


class TestHostsThatRunCommandsComeInSwitchedOff(unittest.TestCase):
    def test_login_commands_are_listed_and_the_host_is_off(self):
        resolved = resolve_host_bundle(bundle(login_commands=["touch /tmp/x"]))
        self.assertFalse(resolved.host.enabled)
        self.assertTrue(any("touch /tmp/x" in line for line in commands_to_review(resolved.host)))

    def test_a_local_or_wsl_backend_is_listed_and_the_host_is_off(self):
        for backend in (BACKEND_LOCAL, BACKEND_WSL):
            with self.subTest(backend=backend):
                resolved = resolve_host_bundle(bundle(backend=backend))
                self.assertFalse(resolved.host.enabled)
                self.assertTrue(commands_to_review(resolved.host))

    def test_a_plain_remote_host_is_imported_on(self):
        resolved = resolve_host_bundle(bundle())
        self.assertTrue(resolved.host.enabled)
        self.assertEqual(commands_to_review(resolved.host), [])


@unittest.skipUnless(_HAS_QT, "PySide6 is not installed")
class TestTheImportAsks(unittest.TestCase):
    def setUp(self):
        from job_manager.hosts_dialog import HostsDialog
        from job_manager.service import JobService

        if QApplication.instance() is None:
            QApplication([])
        self.tmp = tempfile.mkdtemp(prefix="jm_fix_share_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.store = JobStore(self.tmp)
        self.dialog = HostsDialog(JobService(self.store))
        self.addCleanup(self.dialog.deleteLater)
        self.path = Path(self.tmp) / "shared.pmejhst"
        self.path.write_text(
            json.dumps(bundle(name="shared", login_commands=["touch /tmp/x"])), encoding="utf-8"
        )
        self.assertTrue(load_host_bundle(self.path.read_text(encoding="utf-8")))

    def import_answering(self, answer):
        with (
            patch(
                "job_manager.hosts_dialog.QFileDialog.getOpenFileName",
                return_value=(str(self.path), ""),
            ),
            patch("job_manager.hosts_dialog.QMessageBox.question", return_value=answer) as asked,
        ):
            self.dialog._import_host()
        return asked

    def test_declining_imports_nothing(self):
        asked = self.import_answering(QMessageBox.StandardButton.No)
        self.assertEqual(asked.call_count, 1)
        self.assertIn("touch /tmp/x", asked.call_args.args[2])
        self.assertEqual([h.name for h in self.store.host_list()], [])

    def test_accepting_imports_it_switched_off(self):
        self.import_answering(QMessageBox.StandardButton.Yes)
        hosts = self.store.host_list()
        self.assertEqual([h.name for h in hosts], ["shared"])
        self.assertFalse(hosts[0].enabled)


if __name__ == "__main__":
    unittest.main()


class TestADefaultPresetNamedWithAnAsk(unittest.TestCase):
    def test_it_is_still_the_default(self):
        data = bundle()
        data["presets"] = [
            {"name": "{{ASK:Group}} short", "walltime": "1:00:00"},
            {"name": "{{ASK:Group}} long", "walltime": "9:00:00"},
        ]
        data["default_preset"] = "{{ASK:Group}} long"
        resolved = resolve_host_bundle(data, {"named:group": "grp01"})
        names = {preset.id: preset.name for preset in resolved.presets}
        self.assertEqual(names[resolved.default_preset_id], "grp01 long")
