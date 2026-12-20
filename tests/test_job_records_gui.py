"""Job records as the job window and the service handle them.

Writing records from a list -- the live one, an opened archive, into results
folders, onto hosts or into a folder the results were moved to -- restoring a
host's jobs into the list, and the note history every change leaves behind.
"""

from __future__ import annotations

import json
import os
import re
from unittest.mock import patch

import pytest

pytest.importorskip("PySide6.QtWidgets", reason="PySide6 is not installed")

from job_manager import dialect  # noqa: E402
from job_manager.job_metadata import METADATA_NAME, build_record, read_file  # noqa: E402
from job_manager.jobs_dialog import JobsDialog  # noqa: E402
from job_manager.models import (  # noqa: E402
    SENTINEL_NAME,
    STATE_DONE,
    STATE_RUNNING,
    STATE_SUBMITTED,
    Job,
)
from job_manager.transport.base import CommandResult  # noqa: E402

from .fakes import FakeTransport, make_job  # noqa: E402
from .test_dialogs import DialogTestCase  # noqa: E402


class HostFiles(FakeTransport):
    """Answers every marked file read from a dict, the way a host would."""

    def __init__(self, host, files=None):
        super().__init__(host)
        self.files = dict(files or {})

    def run(self, cmd, timeout=None):
        reads = re.findall(r'echo "(@@[^"]+@@)"; cat (\S+) 2>/dev/null', cmd)
        if reads:
            self.commands.append(cmd)
            out = []
            for mark, path in reads:
                out += [mark, self.files.get(path, dialect.MISSING)]
            return CommandResult(0, "\n".join(out) + "\n", "")
        moved = re.fullmatch(r"mv -f (\S+) (\S+)", cmd)
        if moved and moved.group(1) in self.files:
            self.commands.append(cmd)
            self.files[moved.group(2)] = self.files.pop(moved.group(1))
            return CommandResult(0, "", "")
        return super().run(cmd, timeout)

    def upload(self, local_path, remote_path):
        super().upload(local_path, remote_path)
        self.files[remote_path] = self.uploaded_text.get(remote_path, "")

    def written_record(self, directory: str) -> dict:
        staged = [
            text
            for remote, text in self.uploaded_text.items()
            if remote.startswith(f"{directory}/{METADATA_NAME}")
        ]
        return json.loads(staged[-1])


def chosen(results=True, hosts=False, other=""):
    """A stand-in for the dialog, answered as if the user had ticked these."""

    class Answer:
        def __init__(self, *_args, **_kwargs):
            self.chk_results = _Box(results)
            self.chk_hosts = _Box(hosts)

        def exec(self):
            return 1

        def other_dir(self):
            return other

    return patch("job_manager.write_records_dialog.WriteRecordsDialog", Answer)


class _Box:
    def __init__(self, checked):
        self.checked = checked

    def isChecked(self):
        return self.checked


class RecordsCase(DialogTestCase):
    def setUp(self):
        super().setUp()
        self.results = os.path.join(self.tmp, "results", "2026_opt")
        os.makedirs(self.results)
        self.transport = HostFiles(self.host).when("pwd -P", stdout="/home/me/r\nme\nlogin01\n")
        self.service.transport_for = lambda host: self.transport

    def old_job(self, **fields) -> Job:
        defaults = dict(
            id="old1",
            name="opt",
            host_id=self.host.id,
            remote_dir="~/runs/r1",
            remote_job_id="4242",
            state=STATE_DONE,
            local_dir=self.results,
            note="kept for the paper",
        )
        defaults.update(fields)
        return Job(**defaults)

    def window(self) -> JobsDialog:
        dialog = JobsDialog(self.service)
        self.addCleanup(dialog.close)
        return dialog


class TestWritingFromAnArchive(RecordsCase):
    def open_archive(self) -> JobsDialog:
        self.store.add_job(self.old_job())
        path, _ = self.store.clear_jobs()
        with open(path, "rb") as handle:
            self.archive_bytes = handle.read()
        self.archive_path = path
        dialog = self.window()
        self.assertTrue(dialog.open_job_list(path))
        self.assertTrue(dialog.viewing_archive())
        return dialog

    def test_the_action_is_offered_while_viewing_an_archive(self):
        dialog = self.open_archive()
        self.assertTrue(dialog.job_actions["write_records"].isEnabled())

    def test_records_go_into_the_results_folders(self):
        dialog = self.open_archive()
        with chosen(results=True):
            dialog._write_job_records()
        record = read_file(os.path.join(self.results, METADATA_NAME))
        self.assertIsNotNone(record)
        self.assertEqual(record["job"]["id"], "old1")
        self.assertEqual(record["job"]["note"], "kept for the paper")
        self.assertEqual(record["history"][-1]["event"], "recorded")

    def test_and_onto_the_host_with_what_it_says_about_itself(self):
        dialog = self.open_archive()
        with chosen(results=False, hosts=True):
            dialog._write_job_records()
        record = self.transport.written_record("~/runs/r1")
        self.assertEqual(record["job"]["remote_job_id"], "4242")
        self.assertEqual(record["execution"]["absolute_dir"], "/home/me/r")
        self.assertTrue(self.transport.ran(f"mv -f ~/runs/r1/{METADATA_NAME}."))

    def test_the_archive_and_the_live_list_are_left_alone(self):
        dialog = self.open_archive()
        with chosen(results=True, hosts=True):
            dialog._write_job_records()
        with open(self.archive_path, "rb") as handle:
            self.assertEqual(handle.read(), self.archive_bytes)
        self.assertEqual(self.store.jobs, {})

    def test_a_folder_the_results_were_moved_to(self):
        moved = os.path.join(self.tmp, "moved")
        os.makedirs(os.path.join(moved, "2026_opt"))
        dialog = self.open_archive()
        with chosen(results=False, other=moved):
            dialog._write_job_records()
        self.assertIsNotNone(read_file(os.path.join(moved, "2026_opt", METADATA_NAME)))

    def test_a_job_that_matches_nothing_there_is_recorded_in_the_folder_itself(self):
        moved = os.path.join(self.tmp, "moved")
        os.makedirs(moved)
        dialog = self.open_archive()
        with chosen(results=False, other=moved):
            dialog._write_job_records()
        self.assertEqual(os.listdir(moved), [".moleditpy_job_old1.json"])

    def test_an_unreachable_host_is_counted_not_raised(self):
        dialog = self.open_archive()
        self.service.transport_for = lambda host: (_ for _ in ()).throw(OSError("down"))
        messages = []
        with patch.object(dialog, "_append_message", side_effect=messages.append):
            with chosen(results=True, hosts=True):
                dialog._write_job_records()
        self.assertIn("1 could not be written", messages[-1])
        self.assertIsNotNone(read_file(os.path.join(self.results, METADATA_NAME)))


class TestWritingFromTheLiveList(RecordsCase):
    def test_only_the_selected_jobs_are_written(self):
        other_dir = os.path.join(self.tmp, "results", "other")
        os.makedirs(other_dir)
        self.store.add_job(self.old_job(submitted_at=2.0))
        self.store.add_job(self.old_job(id="old2", local_dir=other_dir, submitted_at=1.0))
        dialog = self.window()
        dialog.table.selectRow(0)
        with chosen(results=True):
            dialog._write_job_records()
        self.assertTrue(os.path.exists(os.path.join(self.results, METADATA_NAME)))
        self.assertFalse(os.path.exists(os.path.join(other_dir, METADATA_NAME)))


class TestNoteHistory(RecordsCase):
    def test_each_note_is_kept_and_sent_to_the_job_directory(self):
        job = self.old_job(note="")
        self.store.add_job(job)
        self.service.set_note(job, "first")
        self.service.set_note(job, "second")
        self.service.set_note(job, "")
        self.assertEqual([e["note"] for e in job.note_history], ["first", "second", ""])
        record = self.transport.written_record("~/runs/r1")
        notes = [e["note"] for e in record["history"] if e["event"] == "note"]
        self.assertEqual(notes, ["first", "second", ""])
        self.assertEqual(record["history"][-1]["previous"], "second")

    def test_the_same_note_again_is_not_a_change(self):
        job = self.old_job(note="same")
        self.store.add_job(job)
        self.service.set_note(job, "same")
        self.assertEqual(job.note_history, [])

    def test_the_history_survives_saving_and_loading(self):
        job = self.old_job(note="")
        self.store.add_job(job)
        self.service.set_note(job, "first")
        self.store.reload_jobs()
        reloaded = self.store.jobs["old1"]
        self.assertEqual(reloaded.note_history[0]["note"], "first")

    def test_the_details_window_lists_them(self):
        job = self.old_job(note="")
        self.store.add_job(job)
        self.service.set_note(job, "first")
        from job_manager.jobs_dialog import _note_history_lines

        self.assertIn("first", _note_history_lines(job)[0])


class TestRestoringFromTheHost(RecordsCase):
    def host_with(self, *jobs, sentinels=()):
        listing = "\n".join(f"{job.id}/{METADATA_NAME}" for job in jobs)
        self.transport.when("find .", stdout=listing + "\n")
        for job in jobs:
            path = f"{self.host.remote_root}/{job.id}/{METADATA_NAME}"
            self.transport.files[path] = json.dumps(build_record(job, self.host))
        for job, rc in sentinels:
            self.transport.files[f"{job.remote_dir}/{SENTINEL_NAME}"] = rc

    def test_finished_and_running_jobs_come_back_quietly(self):
        finished = make_job(
            id="f1", remote_dir="~/moleditpy_jobs/f1", remote_job_id="10", state=STATE_SUBMITTED
        )
        running = make_job(
            id="r1", remote_dir="~/moleditpy_jobs/r1", remote_job_id="11", state=STATE_RUNNING
        )
        self.host_with(finished, running, sentinels=[(finished, "0")])
        heard, results = [], []
        self.service.job_finished.connect(lambda *args: heard.append(args))
        self.service.restore_from_host(
            self.host, lambda added, found: results.append((added, found))
        )
        self.assertEqual(results, [(2, 2)])
        self.assertEqual(self.store.jobs["f1"].state, STATE_DONE)
        self.assertEqual(self.store.jobs["r1"].state, STATE_RUNNING)
        self.assertEqual(self.store.jobs["f1"].host_id, self.host.id)
        self.assertEqual(heard, [], "a restored job must not announce itself as just finished")

    def test_a_recorded_end_without_a_sentinel_stands(self):
        cancelled = make_job(
            id="c1", remote_dir="~/moleditpy_jobs/c1", remote_job_id="12", state="CANCELLED"
        )
        self.host_with(cancelled)
        self.service.restore_from_host(self.host, lambda added, found: None)
        self.assertEqual(self.store.jobs["c1"].state, "CANCELLED")

    def test_a_job_already_listed_is_not_added_twice(self):
        job = make_job(id="f1", remote_dir="~/moleditpy_jobs/f1", remote_job_id="10")
        self.store.add_job(Job.from_dict(job.to_dict()))
        self.host_with(job)
        results = []
        self.service.restore_from_host(
            self.host, lambda added, found: results.append((added, found))
        )
        self.assertEqual(results, [(0, 0)])


class TestWriteRecordsDialog(RecordsCase):
    def test_defaults_validation_and_browse(self):
        from PySide6.QtWidgets import QDialogButtonBox, QFileDialog
        from job_manager.write_records_dialog import WriteRecordsDialog

        dialog = WriteRecordsDialog(3, selected=True, start_dir="")
        self.addCleanup(dialog.deleteLater)
        ok_btn = dialog.buttons.button(QDialogButtonBox.StandardButton.Ok)

        self.assertTrue(dialog.chk_results.isChecked())
        self.assertFalse(dialog.chk_hosts.isChecked())
        self.assertFalse(dialog.chk_other.isChecked())
        self.assertTrue(ok_btn.isEnabled())
        self.assertEqual(dialog.other_dir(), "")

        # Unchecking everything disables Write.
        dialog.chk_results.setChecked(False)
        self.assertFalse(ok_btn.isEnabled())

        # Checking "other" with a missing path keeps Write disabled.
        dialog.chk_other.setChecked(True)
        dialog.txt_other.setText(os.path.join(self.tmp, "does-not-exist"))
        self.assertFalse(ok_btn.isEnabled())

        # Browsing to an existing folder populates txt_other, checks chk_other, and enables Write.
        with patch.object(QFileDialog, "getExistingDirectory", return_value=self.tmp):
            dialog._browse()
        self.assertTrue(dialog.chk_other.isChecked())
        self.assertEqual(dialog.other_dir(), self.tmp)
        self.assertTrue(ok_btn.isEnabled())

        # Empty browse result leaves the current path untouched.
        with patch.object(QFileDialog, "getExistingDirectory", return_value=""):
            dialog._browse()
        self.assertEqual(dialog.other_dir(), self.tmp)
