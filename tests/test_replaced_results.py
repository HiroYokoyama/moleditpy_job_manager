"""Job Files for a job whose results a later run has written over.

Results land beside the input, so running mol.inp again replaces mol.out. The
first job still listed that path as its own download: Job Files showed it as
"Local" and opened the second job's output for the first.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

import pytest

pytest.importorskip("PySide6.QtWidgets", reason="PySide6 is not installed")

from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from job_manager.job_metadata import build_record  # noqa: E402
from job_manager.models import STATE_DONE, Job  # noqa: E402
from job_manager.output_file_dialog import (  # noqa: E402
    CHANGED_TEXT,
    IS_REMOTE_ROLE,
    PATH_ROLE,
    OutputFileSelectorDialog,
)
from job_manager.service import JobService  # noqa: E402
from job_manager.store import JobStore  # noqa: E402

from .fakes import FakeTransport, make_host  # noqa: E402
from .test_poller import SyncPool  # noqa: E402


class TestJobFilesOfAnOlderJob(unittest.TestCase):
    """mol.inp run twice, with real downloads into one folder."""

    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        self.tmp = tempfile.mkdtemp(prefix="replaced_gui_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.work = os.path.join(self.tmp, "work")
        os.makedirs(self.work)
        self.store = JobStore(os.path.join(self.tmp, "store"))
        self.host = make_host()
        self.store.add_host(self.host)
        self.service = JobService(self.store)
        self.service.pool = SyncPool()
        self.addCleanup(self.service.shutdown)
        self.transport = FakeTransport(self.host).when("ls -p", stdout="mol.out\n")
        self.service.transport_for = lambda host: self.transport
        self.path = os.path.join(self.work, "mol.out")
        self.first = self.run_job("first", 100.0)
        self.second = self.run_job("second", 200.0)

    def run_job(self, name, ended):
        job = Job(
            id=name,
            name=name,
            host_id=self.host.id,
            remote_dir=f"/scratch/{name}",
            local_dir=self.work,
            state=STATE_DONE,
            finished_at=ended,
            fetch_globs=["*.out"],
        )
        self.store.add_job(job)
        self.assertTrue(self.service.download(job))
        self.assertEqual(job.downloaded_files, [self.path])
        return job

    def dialog(self, job, listing=("mol.out",), error=""):
        def listed(_job, on_ok, on_error, owner=None):
            on_error(error) if error else on_ok(list(listing))

        opened = []
        with patch.object(self.service, "list_remote_results", side_effect=listed):
            dialog = OutputFileSelectorDialog(
                self.service, job, on_text_callback=lambda path: opened.append(self.read(path))
            )
        self.addCleanup(dialog.deleteLater)
        return dialog, opened

    @staticmethod
    def read(path):
        with open(path, encoding="utf-8") as handle:
            return handle.read().strip()

    def rows(self, dialog):
        return [(row.text(0), row.text(3)) for row in dialog._all_items]

    def test_the_older_job_offers_its_own_file_from_the_host(self):
        dialog, _ = self.dialog(self.first)
        self.assertEqual(self.rows(dialog), [("mol.out", "On Host (Not Downloaded)")])
        self.assertIn("belong to another job", dialog.lbl_status.text())
        newer, _ = self.dialog(self.second)
        self.assertEqual(self.rows(newer), [("mol.out", "Local")])

    def test_opening_it_leaves_the_newer_result_alone(self):
        dialog, opened = self.dialog(self.first)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            dialog._open_item(dialog._all_items[0], as_text=True)

        self.assertEqual(opened, ["content of /scratch/first/mol.out"])
        self.assertEqual(self.read(self.path), "content of /scratch/second/mol.out")
        # And it is here the next time, without another download.
        again, _ = self.dialog(self.first)
        self.assertEqual(self.rows(again), [("mol.out", "Local")])
        self.assertEqual(
            self.read(again._all_items[0].data(0, PATH_ROLE)), "content of /scratch/first/mol.out"
        )

    def test_the_newer_result_is_not_shown_while_the_host_is_offline(self):
        dialog, _ = self.dialog(self.first, error="host is offline")
        self.assertEqual(self.rows(dialog), [])
        self.assertIn("belong to another job", dialog.lbl_status.text())

    def test_the_newer_job_removed_from_the_list(self):
        self.store.jobs.pop(self.second.id)
        dialog, _ = self.dialog(self.first)
        self.assertTrue(dialog._all_items[0].data(0, IS_REMOTE_ROLE))

    def test_a_file_the_user_changed_stays_when_the_host_has_none(self):
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write("a note of my own\n")
        dialog, _ = self.dialog(self.second, listing=["other.out"])
        self.assertIn(("mol.out", CHANGED_TEXT), self.rows(dialog))
        offline, _ = self.dialog(self.second, error="host is offline")
        self.assertEqual(self.rows(offline), [("mol.out", CHANGED_TEXT)])

    def test_a_copy_cached_while_the_job_was_running_is_not_its_result(self):
        cached = os.path.join(self.store.cache_dir(self.first.id, create=True), "mol.out")
        with open(cached, "w", encoding="utf-8") as handle:
            handle.write("half written\n")
        os.utime(cached, (50.0, 50.0))
        dialog, _ = self.dialog(self.first)
        self.assertTrue(dialog._all_items[0].data(0, IS_REMOTE_ROLE))

    def test_a_file_that_could_not_be_read_keeps_no_older_stamp(self):
        with patch("job_manager.service.file_stamp", return_value=None):
            self.assertTrue(self.service.download(self.second))
        self.assertEqual(self.second.download_stamps, {})
        self.store.jobs.pop(self.first.id)
        dialog, _ = self.dialog(self.second)
        self.assertEqual(self.rows(dialog), [("mol.out", "Local")])

    def test_the_stamps_survive_the_saved_list_and_stay_out_of_the_record(self):
        self.store.save_jobs()
        reread = JobStore(os.path.join(self.tmp, "store"))
        self.assertEqual(reread.jobs["first"].download_stamps, self.first.download_stamps)
        self.assertTrue(self.first.download_stamps)
        self.assertNotIn("download_stamps", build_record(self.first, self.host)["job"])


if __name__ == "__main__":
    unittest.main()
