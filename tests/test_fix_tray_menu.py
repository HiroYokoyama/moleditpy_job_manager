"""Rebuilding the tray menu does not pile up "Active jobs" submenus."""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6.QtWidgets", reason="PySide6 is not installed")

from PySide6.QtCore import QCoreApplication, QEvent, Qt  # noqa: E402
from PySide6.QtWidgets import QMenu  # noqa: E402

from .test_tray import TrayTestCase  # noqa: E402


class TestSubmenus(TrayTestCase):
    def test_each_rebuild_replaces_the_jobs_submenu(self):
        shown = self.presence(self.service())
        controller = shown.tray
        for _ in range(5):
            controller._rebuild_menu()
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        children = controller.menu.findChildren(QMenu, options=Qt.FindDirectChildrenOnly)
        self.assertEqual(len(children), 1)
