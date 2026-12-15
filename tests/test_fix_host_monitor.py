"""Host Monitor cards rebuilt for a changed host list keep what the old ones showed."""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6.QtWidgets", reason="PySide6 is not installed")

from .fakes import make_host  # noqa: E402
from .test_host_monitor_gui import HostMonitorTestCase  # noqa: E402


class TestARebuild(HostMonitorTestCase):
    def rebuild(self, dialog):
        self.store.add_host(make_host(id="second", name="workstation"))
        dialog._sync_cards()
        self.assertIn("second", dialog.cards)

    def test_show_history_stays_open(self):
        dialog = self.monitor()
        dialog.action_history.setChecked(True)
        self.rebuild(dialog)
        for card in dialog.cards.values():
            self.assertTrue(card.expanded, card.host.name)

    def test_the_graph_and_the_last_reading_are_kept(self):
        dialog = self.monitor()
        dialog._sample_all()
        dialog._sample_all()
        before = list(dialog.cards[self.host.id].graph_cpu.values)
        self.assertGreaterEqual(len(before), 2)
        self.rebuild(dialog)
        card = dialog.cards[self.host.id]
        self.assertEqual(list(card.graph_cpu.values), before)
        self.assertNotEqual(card.meter_load.detail, "")
