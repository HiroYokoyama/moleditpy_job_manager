"""The submit window: relay waits, template fetch patterns, the chain row, errors."""

from __future__ import annotations

import os
from unittest.mock import patch

import pytest

pytest.importorskip("PySide6.QtWidgets", reason="PySide6 is not installed")

from job_manager.models import STATE_RUNNING  # noqa: E402
from job_manager.submission_templates import SubmissionTemplates, unique_labels  # noqa: E402
from job_manager.submit_dialog import SubmitDialog  # noqa: E402
from job_manager.template_editor_dialog import TemplateEditorDialog  # noqa: E402
from PySide6.QtWidgets import QComboBox, QLineEdit, QWidget  # noqa: E402

from .fakes import make_host, make_job, make_preset  # noqa: E402
from .test_dialogs import DialogTestCase  # noqa: E402


class SubmitWindowCase(DialogTestCase):
    def dialog(self) -> SubmitDialog:
        dialog = SubmitDialog(self.service)
        self.addCleanup(dialog.deleteLater)
        return dialog

    def running(self, job_id, submitted_at, **fields):
        job = make_job(
            id=job_id,
            name=job_id,
            host_id=self.host.id,
            state=STATE_RUNNING,
            remote_job_id=str(100 + int(submitted_at)),
            remote_dir=f"/home/tester/jobs/{job_id}",
            submitted_at=float(submitted_at),
            **fields,
        )
        self.store.add_job(job)
        return job

    def relay_dialog(self, source: str) -> SubmitDialog:
        template = self.make_input("run.inp")
        with open(template, "w", encoding="utf-8") as handle:
            handle.write("[prevfile:.xyz]\n")
        dialog = self.dialog()
        dialog.add_files([template])
        dialog.txt_command.setText("orca {input} > {stem}.out")
        dialog.box_relay.setChecked(True)
        index = dialog.cmb_relay_source.findText(source)
        self.assertGreaterEqual(index, 0)
        dialog.cmb_relay_source.setCurrentIndex(index)
        return dialog


class TestARunningRelaySourceIsWaitedFor(SubmitWindowCase):
    def test_a_chain_behind_an_unrelated_job_is_refused(self):
        # A (the source) then B, both running; "run after" picks B, which
        # does not wait for A, so the copy would read A's files mid-write.
        self.running("source", 1)
        self.running("other", 2)
        dialog = self.relay_dialog("source")
        dialog.chk_chain.setChecked(True)
        self.assertEqual(dialog.chain_predecessor().id, "other")
        with (
            patch.object(self.service, "submit") as submit,
            patch("job_manager.submit_dialog.QMessageBox.warning") as warn,
        ):
            dialog._submit()
        submit.assert_not_called()
        warn.assert_called_once()
        self.assertIn("source", warn.call_args.args[2])

    def test_a_chain_already_behind_the_source_is_kept(self):
        self.running("source", 1)
        self.running("later", 2, after_job_id="source")
        dialog = self.relay_dialog("source")
        dialog.chk_chain.setChecked(True)
        with patch.object(self.service, "submit") as submit:
            dialog._submit()
        self.assertEqual(submit.call_args.kwargs["after_job"].id, "later")

    def test_a_full_slot_limit_joins_the_sources_lane(self):
        self.host.max_concurrent = 2
        self.store.save_settings()
        self.running("source", 1)
        self.running("source-next", 2, after_job_id="source")
        self.running("other", 3)
        dialog = self.relay_dialog("source")
        # The shortest lane is the unrelated job's.
        self.assertEqual(dialog.chain_predecessor().id, "other")
        with patch.object(self.service, "submit") as submit:
            dialog._submit()
        self.assertEqual(submit.call_args.kwargs["after_job"].id, "source-next")


class TestTemplateFetchPatterns(SubmitWindowCase):
    def test_a_suggested_template_replaces_the_default_patterns(self):
        dialog = self.dialog()
        dialog.prefill(files=[self.make_input("water.gjf")])
        self.assertEqual(dialog.txt_command.text(), "g16 {input}")
        self.assertIn("*.chk", dialog.txt_globs.text())

    def test_a_template_picked_by_hand_brings_its_patterns(self):
        dialog = self.dialog()
        dialog.add_files([self.make_input("water.gjf")])
        index = dialog.cmb_template.findText("Gaussian 16")
        self.assertGreaterEqual(index, 0)
        dialog.cmb_template.setCurrentIndex(index)
        dialog.cmb_template.activated.emit(index)
        self.assertIn("*.chk", dialog.txt_globs.text())

    def test_patterns_the_user_typed_are_kept(self):
        dialog = self.dialog()
        dialog.txt_globs.setText("*.mine")
        dialog.prefill(files=[self.make_input("water.gjf")])
        self.assertEqual(dialog.txt_globs.text(), "*.mine")


class TestTheChainRow(SubmitWindowCase):
    def test_ticking_run_after_updates_the_preview(self):
        self.running("first", 1)
        dialog = self.dialog()
        dialog.add_files([self.make_input()])
        self.assertNotIn("dependency", dialog.txt_preview.toPlainText())
        dialog.chk_chain.setChecked(True)
        self.assertIn("dependency", dialog.txt_preview.toPlainText())

    def test_a_job_submitted_elsewhere_enables_run_after(self):
        dialog = self.dialog()
        self.assertFalse(dialog.chk_chain.isEnabled())
        self.running("first", 1)
        self.service.jobs_changed.emit()
        self.assertTrue(dialog.chk_chain.isEnabled())

    def test_a_refresh_keeps_the_users_tick_on_a_helper_queue_host(self):
        helper = make_host(id="helper", name="aaa_helper", scheduler="shell")
        self.store.add_host(helper)
        self.store.add_job(
            make_job(id="first", host_id=helper.id, state=STATE_RUNNING, submitted_at=1.0)
        )
        dialog = self.dialog()
        dialog.cmb_host.setCurrentIndex(dialog.cmb_host.findData(helper.id))
        self.assertTrue(dialog.chk_chain.isEnabled())
        dialog.chk_chain.setChecked(True)
        self.service.jobs_changed.emit()
        self.assertTrue(dialog.chk_chain.isChecked())
        dialog.chk_force.setChecked(True)
        dialog.chk_force.setChecked(False)
        self.assertTrue(dialog.chk_chain.isChecked())

    def test_a_closed_window_stops_listening(self):
        dialog = self.dialog()
        dialog.reject()
        with patch.object(dialog, "_update_chain_row") as refresh:
            self.service.jobs_changed.emit()
        refresh.assert_not_called()


class TestASubmissionThatCannotBeSaved(SubmitWindowCase):
    def test_the_window_says_so_and_no_record_is_left_uploading(self):
        dialog = self.dialog()
        dialog.add_files([self.make_input()])
        with (
            patch.object(self.store, "save_jobs", side_effect=OSError("disk full")),
            patch("job_manager.submit_dialog.QMessageBox.warning") as warn,
        ):
            dialog._submit()
        warn.assert_called_once()
        self.assertIn("disk full", warn.call_args.args[2])
        self.assertEqual(self.store.jobs, {})
        self.assertTrue(os.path.isdir(self.tmp))


class TestTheSubmissionWorker(SubmitWindowCase):
    def test_a_job_server_afterany_job_runs_after_a_predecessor_that_failed_early(self):
        from unittest.mock import MagicMock

        from job_manager.models import STATE_FAILED, Job

        server = make_host(id="srv", name="server", backend="job_server")
        self.store.add_host(server)
        failed = Job(id="p", name="first", host_id=server.id, state=STATE_FAILED)
        self.store.add_job(failed)
        backend = MagicMock()
        backend.submit.side_effect = lambda preset, job, files, after: job
        with patch("job_manager.server_backend.backend_for", return_value=backend):
            job = self.service.submit(
                server,
                make_preset(),
                "second",
                [self.make_input()],
                after_job=failed,
                chain_any=True,
            )
        backend.submit.assert_called_once()
        self.assertIsNone(backend.submit.call_args.args[3])
        self.assertNotEqual(self.store.jobs[job.id].state, STATE_FAILED)

    def test_the_input_name_the_worker_settled_on_is_recorded(self):
        import copy

        job = self.service.submit(self.host, make_preset(), "mol", [self.make_input()])
        result = copy.deepcopy(job)
        result.remote_input = "mol.inp"
        job.remote_input = "./mol.inp"
        self.service.submissions._on_submitted(result)
        self.assertEqual(self.store.jobs[job.id].remote_input, "mol.inp")


class TestSameNamedChoices(DialogTestCase):
    def test_labels_are_made_distinct(self):
        self.assertEqual(unique_labels(["a", "b", "a", "a"]), ["a", "b", "a (2)", "a (3)"])

    def test_copying_to_the_second_of_two_same_named_hosts(self):
        first = make_host(id="h-a", name="twin")
        second = make_host(id="h-b", name="twin")
        self.store.add_host(first)
        self.store.add_host(second)
        dialog = TemplateEditorDialog(self.store)
        self.addCleanup(dialog.deleteLater)
        names = [host.name for host in dialog._hosts()]
        position = [h.id for h in dialog._hosts()].index("h-b")
        picked = unique_labels(names)[position]
        with patch(
            "job_manager.template_editor_dialog.QInputDialog.getItem", return_value=(picked, True)
        ):
            self.assertEqual(dialog._choose_host("Copy"), "h-b")

    def test_deleting_the_second_of_two_same_looking_templates(self):
        self.store.add_user_template("run", "a {input}", host_id="gone-1")
        self.store.add_user_template("run", "b {input}", host_id="gone-2")
        parent = QWidget()
        self.addCleanup(parent.deleteLater)
        templates = SubmissionTemplates(
            self.store, lambda: [], QLineEdit(), QLineEdit(), QComboBox(), parent
        )
        shown = [c[0] for c in templates._template_choices()]
        self.assertEqual(shown[0], shown[1])
        second_host = templates._template_choices()[1][2]
        with patch(
            "job_manager.submission_templates.QInputDialog.getItem",
            return_value=(unique_labels(shown)[1], True),
        ):
            templates._delete_user_template()
        left = [t.get("host_id") for t in self.store.user_templates()]
        self.assertNotIn(second_host, left)
        self.assertEqual(len(left), 1)
