"""The text and tail-file windows, and saving a file through a link."""

from __future__ import annotations

import os
from unittest.mock import patch

import pytest

pytest.importorskip("PySide6.QtWidgets", reason="PySide6 is not installed")

from job_manager.tail_file_dialog import TailFileDialog  # noqa: E402
from job_manager.text_dialog import TextDialog  # noqa: E402
from job_manager.text_editor import TextEditorDialog  # noqa: E402

from .test_dialogs import DialogTestCase  # noqa: E402


class TestTheTailWindowCloses(DialogTestCase):
    def test_an_unwritable_settings_file_does_not_keep_it_open(self):
        dialog = TextDialog("log", store=self.store, on_refresh=lambda: None)
        self.addCleanup(dialog.deleteLater)
        dialog.show()
        with patch.object(self.store, "save_settings", side_effect=OSError("read-only")):
            dialog.reject()
        self.assertFalse(dialog.isVisible())


class TestLeavingEditMode(DialogTestCase):
    def editor(self, data: bytes) -> TextEditorDialog:
        self.path = os.path.join(self.tmp, "a.inp")
        with open(self.path, "wb") as handle:
            handle.write(data)
        dialog = TextEditorDialog(self.path)
        self.addCleanup(dialog.deleteLater)
        return dialog

    def test_the_encoding_chosen_by_hand_is_kept(self):
        dialog = self.editor(b"plain\n")
        dialog._reopen(("cp932", b""))
        self.assertEqual(dialog._format.encoding, "cp932")
        dialog.act_edit_mode.setChecked(True)
        dialog.act_edit_mode.setChecked(False)
        self.assertEqual(dialog._format.encoding, "cp932")

    def test_a_file_gone_meanwhile_is_reported_not_raised(self):
        dialog = self.editor(b"plain\n")
        dialog.act_edit_mode.setChecked(True)
        os.remove(self.path)
        dialog.act_edit_mode.setChecked(False)
        self.assertIn("Could not read", dialog.view.toPlainText())
        self.assertTrue(dialog.view.isReadOnly())


class TestTheTailFileDefault(DialogTestCase):
    def test_the_exact_path_wins_over_a_same_named_file_below(self):
        for names in (
            ["water.out", "scratch/water.out"],
            ["scratch/water.out", "water.out"],
        ):
            dialog = TailFileDialog("job", names, default_file="water.out")
            self.addCleanup(dialog.deleteLater)
            self.assertEqual(dialog.chosen(), "water.out", names)

    def test_a_leaf_name_still_finds_the_file(self):
        dialog = TailFileDialog("job", ["a.log", "run/water.out"], default_file="water.out")
        self.addCleanup(dialog.deleteLater)
        self.assertEqual(dialog.chosen(), "run/water.out")


class TestSavingThroughASymlink(DialogTestCase):
    @pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX symlinks")
    def test_the_file_behind_the_link_is_written(self):
        from job_manager.text_document import write_bytes

        real = os.path.join(self.tmp, "real.inp")
        link = os.path.join(self.tmp, "link.inp")
        with open(real, "wb") as handle:
            handle.write(b"old")
        os.symlink(real, link)
        write_bytes(link, b"new")
        self.assertTrue(os.path.islink(link))
        with open(real, "rb") as handle:
            self.assertEqual(handle.read(), b"new")
