"""A Web Monitor whose autostart failed can be switched off in Settings."""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6.QtWidgets", reason="PySide6 is not installed")

from job_manager import web_service  # noqa: E402

from .test_settings_dialog import SettingsTestCase  # noqa: E402


class TestFailedAutostart(SettingsTestCase):
    def test_the_remembered_choice_shows_and_can_be_unticked(self):
        web = web_service.for_service(self.service)
        self.addCleanup(web_service.shutdown_for, self.service)
        # As left by a start that could not bind its port.
        self.service.store.set_pref("host_monitor_web", True)
        self.assertFalse(web.running)
        dialog = self.dialog()
        self.assertTrue(dialog.chk_web.isChecked())
        dialog.chk_web.setChecked(False)
        self.assertFalse(self.saved("host_monitor_web"))
        self.assertFalse(dialog.chk_web.isChecked())
