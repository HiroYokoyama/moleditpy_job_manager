"""The job monitor: chain cancel, details, the State and Queue ID columns, lists."""

from __future__ import annotations

import csv
import json
import os
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("PySide6.QtWidgets", reason="PySide6 is not installed")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QDialog, QMessageBox  # noqa: E402

from job_manager.job_metadata import job_from_records  # noqa: E402
from job_manager.jobs_dialog import COLUMNS, JobsDialog, _note_history_lines  # noqa: E402
from job_manager.models import (  # noqa: E402
    STATE_COMPLETING,
    STATE_PENDING,
    STATE_RUNNING,
    STATE_UPLOADING,
    Job,
)
from job_manager.poller import JobPoller  # noqa: E402
from job_manager.presence import count_jobs  # noqa: E402

from .fakes import make_host, make_job  # noqa: E402
from .test_dialogs import DialogTestCase  # noqa: E402


class MonitorCase(DialogTestCase):
    def setUp(self):
        super().setUp()
        self.dialog = JobsDialog(self.service)
        self.addCleanup(self.dialog.deleteLater)

    def select(self, job_id):
        self.dialog.model.reload()
        row = self.dialog.model.row_of(job_id)
        self.dialog.table.selectRow(
            self.dialog.proxy.mapFromSource(self.dialog.model.index(row, 0)).row()
        )
        self.assertEqual(self.dialog.selected_job().id, job_id)


class TestCancellingAJobWithSuccessors(MonitorCase):
    def setUp(self):
        super().setUp()
        self.first = make_job(id="a", name="first", state=STATE_RUNNING, submitted_at=1.0)
        self.second = make_job(
            id="b", name="second", state=STATE_PENDING, after_job_id="a", submitted_at=2.0
        )
        self.store.add_job(self.first)
        self.store.add_job(self.second)
        self.dialog._has_credentials = lambda job: True
        self.service.cancel = MagicMock()

    def press(self, label):
        def run(box):
            button = next(b for b in box.buttons() if b.text() == label)
            button.click()

        with patch.object(QMessageBox, "exec", run):
            self.dialog._cancel_selected()

    def test_cancel_this_job_only(self):
        self.select("a")
        self.press("Cancel this job")
        self.service.cancel.assert_called_once_with(self.first)

    def test_cancel_the_whole_chain(self):
        self.select("a")
        self.press("Cancel the chain")
        cancelled = [call.args[0].id for call in self.service.cancel.call_args_list]
        self.assertEqual(cancelled, ["b", "a"])


class TestNoteHistoryFromAJobServerRecord(MonitorCase):
    def test_a_user_name_string_is_shown(self):
        job = job_from_records(
            None,
            {
                "job": {"id": "s1", "name": "web"},
                "note_history": [{"at": 1.7e9, "by": "user01", "note": "hi"}],
            },
        )
        lines = _note_history_lines(job)
        self.assertEqual(len(lines), 1)
        self.assertIn("user01: hi", lines[0])

    def test_a_bad_stamp_does_not_stop_the_details(self):
        job = Job(note_history=[{"at": "soon", "by": {"user": "user01"}, "note": "x"}])
        self.assertEqual(_note_history_lines(job), ["- user01: x"])
        self.assertIn("user01", self.dialog._describe(job))


class TestTheStateColumn(MonitorCase):
    def state_text(self, job_id):
        self.dialog.model.reload()
        row = self.dialog.model.row_of(job_id)
        index = self.dialog.model.index(row, COLUMNS.index("State"))
        return self.dialog.model.data(index, Qt.ItemDataRole.DisplayRole)

    def test_a_held_job_keeps_its_reason_over_its_queue_position(self):
        self.store.add_job(make_job(id="p", name="first", state=STATE_RUNNING, submitted_at=1.0))
        waiting = make_job(id="w", name="second", state=STATE_PENDING, after_job_id="p")
        waiting.server_job_id = "srv-2"
        waiting.server_queue_ahead = 0
        self.store.add_job(waiting)
        self.assertEqual(self.state_text("w"), "HELD — After: first")

    def test_a_queued_server_job_shows_its_position(self):
        queued = make_job(id="q", name="queued", state=STATE_PENDING)
        queued.server_job_id = "srv-3"
        queued.server_queue_ahead = 2
        self.store.add_job(queued)
        self.assertTrue(self.state_text("q").startswith("QUEUED ("))


class TestTheQueueIdColumn(MonitorCase):
    def ordered(self, ids):
        for number, queue_id in enumerate(ids):
            self.store.add_job(make_job(id=f"j{number}", name=queue_id, remote_job_id=queue_id))
        self.dialog.model.reload()
        self.dialog.proxy.sort(COLUMNS.index("Queue ID"), Qt.SortOrder.AscendingOrder)
        return [
            self.dialog.proxy.index(row, COLUMNS.index("Queue ID")).data()
            for row in range(self.dialog.proxy.rowCount())
        ]

    def test_pbs_ids_sort_by_their_number(self):
        self.assertEqual(
            self.ordered(["1000.srv", "999.srv", "20.srv"]), ["20.srv", "999.srv", "1000.srv"]
        )

    def test_helper_queue_entries_past_9999_sort_by_their_number(self):
        self.assertEqual(
            self.ordered(["job_10000_b.sh", "job_9999_a.sh"]), ["job_9999_a.sh", "job_10000_b.sh"]
        )


class TestCsvExport(MonitorCase):
    def test_a_name_without_csv_still_gets_a_csv(self):
        self.store.add_job(make_job(id="a", name="=cmd"))
        path = os.path.join(self.tmp, "report.txt")
        with patch(
            "job_manager.jobs_dialog.QFileDialog.getSaveFileName",
            return_value=(path, "CSV (*.csv)"),
        ):
            self.dialog._export(".csv")
        with open(path, encoding="utf-8", newline="") as handle:
            rows = list(csv.reader(handle))
        self.assertEqual(rows[1][1], "'=cmd")

    def test_the_store_writes_csv_whatever_the_name(self):
        store = self.store
        store.add_job(make_job(id="a"))
        path = os.path.join(self.tmp, "report.txt")
        store.export_jobs(path, as_csv=True)
        with open(path, encoding="utf-8") as handle:
            self.assertTrue(handle.readline().startswith("id,"))


class TestSubmitWindowsFinishTwice(MonitorCase):
    def test_a_second_finished_is_harmless(self):
        fake = QDialog()
        self.addCleanup(fake.deleteLater)
        with patch("job_manager.submit_dialog.SubmitDialog", return_value=fake):
            self.dialog.open_submit_dialog()
        self.assertIn(fake, self.dialog._submit_windows)
        raised = []
        with patch("sys.excepthook", lambda *info: raised.append(info[1])):
            fake.finished.emit(0)
            fake.finished.emit(0)
        self.assertEqual(raised, [])
        self.assertNotIn(fake, self.dialog._submit_windows)


class TestSwitchingListsMidTransfer(MonitorCase):
    def setUp(self):
        super().setUp()
        self.store.add_job(make_job(id="u", name="uploading", state=STATE_UPLOADING))
        other = os.path.join(self.tmp, "other.pmejbs")
        with open(other, "w", encoding="utf-8") as handle:
            json.dump({"version": 2, "jobs": [make_job(id="x").to_dict()]}, handle)
        self.other = other

    def test_opening_another_list_is_refused(self):
        with (
            patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes),
            patch("job_manager.jobs_dialog.QMessageBox.warning") as warn,
        ):
            self.assertFalse(self.dialog.open_job_list(self.other))
        warn.assert_called_once()
        self.assertIn("u", self.store.jobs)
        self.assertEqual(self.store.jobs_path, self.store.default_jobs_path)

    def test_clearing_is_refused(self):
        with (
            patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes),
            patch("job_manager.jobs_dialog.QMessageBox.warning") as warn,
        ):
            self.dialog._clear_jobs()
        warn.assert_called_once()
        self.assertIn("u", self.store.jobs)


class TestCountsAndPolling(MonitorCase):
    def test_completing_counts_as_running(self):
        self.store.add_job(make_job(id="c", state=STATE_COMPLETING))
        self.assertEqual(count_jobs(self.store)["running"], 1)

    def test_a_note_changed_on_the_server_is_kept_in_the_history(self):
        server = make_host(id="srv", name="server", backend="job_server")
        self.store.add_host(server)
        self.store.add_job(
            Job(id="n", host_id=server.id, remote_job_id="s1", state=STATE_PENDING, note="old")
        )
        poller = JobPoller(self.store, lambda h: None)
        self.addCleanup(poller.stop)
        poller._on_poll_finished(server.id, {"n": STATE_PENDING}, {}, {}, {}, {"n": "new"})
        history = self.store.jobs["n"].note_history
        self.assertEqual(history[-1]["note"], "new")
        self.assertEqual(history[-1].get("source"), "Job Server")
