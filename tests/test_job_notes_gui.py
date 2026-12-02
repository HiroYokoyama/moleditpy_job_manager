"""The Submit window and the job list carry a job's note."""

from unittest.mock import patch

import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import Qt  # noqa: E402

from job_manager.job_table import COLUMNS  # noqa: E402
from job_manager.jobs_dialog import JobsDialog  # noqa: E402
from job_manager.models import NOTE_MAX, STATE_DONE, Job  # noqa: E402
from job_manager.submit_dialog import SubmitDialog  # noqa: E402

from .test_dialogs import DialogTestCase  # noqa: E402


class TestNoteUi(DialogTestCase):
    def test_submit_window_has_a_bounded_note_field(self):
        dialog = SubmitDialog(self.service)
        self.addCleanup(dialog.deleteLater)
        assert dialog.txt_note.maxLength() == NOTE_MAX
        assert dialog.txt_note.text() == ""

    def test_job_list_shows_the_first_line_and_the_whole_note_on_hover(self):
        self.store.add_job(
            Job(id="n1", name="myjob", host_id=self.host.id, state=STATE_DONE, note="first\nsecond")
        )
        dialog = JobsDialog(self.service)
        self.addCleanup(dialog.deleteLater)
        assert COLUMNS[-1] == "Note"
        cell = dialog.model.index(0, COLUMNS.index("Note"))
        assert cell.data(Qt.ItemDataRole.DisplayRole) == "first"
        assert cell.data(Qt.ItemDataRole.ToolTipRole) == "first\nsecond"

    def test_edit_note_action_changes_any_job(self):
        job = Job(id="n2", name="myjob", host_id=self.host.id, state=STATE_DONE)
        self.store.add_job(job)
        dialog = JobsDialog(self.service)
        self.addCleanup(dialog.deleteLater)
        dialog.table.selectRow(0)
        assert dialog.job_actions["note"].isEnabled()
        with (
            patch(
                "job_manager.jobs_dialog.QInputDialog.getMultiLineText",
                return_value=("checked", True),
            ),
            patch.object(self.service, "set_note") as update,
        ):
            dialog._note_selected()
        update.assert_called_once_with(job, "checked")


def test_poller_carries_a_server_changed_note_back_and_saves_it(tmp_path):
    from job_manager.poller import JobPoller
    from job_manager.store import JobStore

    from .fakes import make_host

    store = JobStore(str(tmp_path))
    host = make_host()
    store.add_host(host)
    poller = JobPoller(store, lambda h: None)
    try:
        store.add_job(Job(id="a", host_id=host.id, remote_job_id="s1", state="PENDING", note="old"))
        saved = []
        store.save_jobs = lambda *a, **k: saved.append(1)
        poller._on_poll_finished(host.id, {"a": "PENDING"}, {}, {}, {}, {"a": "edited there"})
        assert store.jobs["a"].note == "edited there"
        assert saved
    finally:
        poller.stop()


class TestNoteResubmitAndDetails(DialogTestCase):
    def test_resubmit_keeps_the_note_and_details_show_it(self):
        job = Job(
            id="r1",
            name="myjob",
            host_id=self.host.id,
            state=STATE_DONE,
            note="keep me",
            preset={"command_template": "mycommand {input}"},
        )
        self.store.add_job(job)
        dialog = JobsDialog(self.service)
        self.addCleanup(dialog.deleteLater)
        dialog.table.selectRow(0)
        assert "keep me" in dialog._describe(job)
        dialog._resubmit_selected()
        window = dialog._submit_windows[-1]
        self.addCleanup(window.deleteLater)
        assert window.txt_note.text() == "keep me"
