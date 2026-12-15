"""A web monitor token that cannot be written is reported, not raised into a slot."""

from __future__ import annotations

import unittest
import unittest.mock

import pytest

pytest.importorskip("PySide6.QtWidgets", reason="PySide6 is not installed")

from .test_host_monitor_gui import HostMonitorTestCase  # noqa: E402


class TestATokenThatCannotBeWritten(HostMonitorTestCase):
    def test_start_reports_it_rather_than_raising(self):
        web = self.web()
        with unittest.mock.patch(
            "job_manager.web_monitor.ensure_web_token", side_effect=PermissionError("denied")
        ):
            self.assertFalse(web.start())
        self.assertIn("denied", web.error)
        self.assertFalse(web.running)
        self.assertFalse(self.store.get_pref("host_monitor_web", False))

    def test_renew_reports_it_rather_than_raising(self):
        from job_manager.web_monitor_dialog import WebMonitorDialog

        self.web().start()
        with unittest.mock.patch(
            "job_manager.web_monitor_dialog.tailscale_available", lambda: False
        ):
            window = WebMonitorDialog(self.web(), parent=None)
        self.addCleanup(window.deleteLater)
        warned = []
        Yes = web_monitor_dialog_yes()
        with (
            unittest.mock.patch(
                "job_manager.web_monitor_dialog.QMessageBox.question", return_value=Yes
            ),
            unittest.mock.patch(
                "job_manager.web_monitor_dialog.QMessageBox.warning",
                lambda *a, **k: warned.append(a),
            ),
            unittest.mock.patch(
                "job_manager.web_monitor.ensure_web_token", side_effect=OSError("disk full")
            ),
        ):
            window._renew()
        self.assertEqual(len(warned), 1)
        self.assertIn("disk full", warned[0][2])


def web_monitor_dialog_yes():
    from PySide6.QtWidgets import QMessageBox

    return QMessageBox.StandardButton.Yes


if __name__ == "__main__":
    unittest.main()
