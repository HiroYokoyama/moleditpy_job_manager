"""Submission controls can be reused without constructing a service or wizard."""

import hashlib
import os
from unittest.mock import Mock

import pytest

pytest.importorskip("PySide6.QtWidgets", reason="PySide6 is not installed")

import shiboken6  # noqa: E402
from PySide6.QtWidgets import QComboBox, QLineEdit, QWidget  # noqa: E402

from job_manager.command_templates import CommandTemplate  # noqa: E402
from job_manager.host_profile_form import HostProfileForm  # noqa: E402
from job_manager.models import HostProfile  # noqa: E402
from job_manager.store import JobStore  # noqa: E402
from job_manager.submission_resources import SubmissionResources  # noqa: E402
from job_manager.submission_templates import SubmissionTemplates  # noqa: E402


@pytest.mark.parametrize("limit", [64, 0])
def test_an_input_edited_after_submit_does_not_run_changed(tmp_path, monkeypatch, limit):
    from job_manager import submission_workflow

    monkeypatch.setattr(submission_workflow, "SNAPSHOT_BYTES", limit)
    source = tmp_path / "mol.inp"
    source.write_text("! first", encoding="utf-8")
    snapshot = submission_workflow.InputSnapshot([str(source)])
    source.write_text("! the next calculation", encoding="utf-8")
    if not limit:
        with pytest.raises(ValueError, match="mol.inp was changed"):
            snapshot.check()
        return
    snapshot.check()
    [copy] = snapshot.paths
    assert os.path.basename(copy) == "mol.inp"
    with open(copy, encoding="utf-8") as handle:
        assert handle.read() == "! first"
    assert snapshot.digests() == {"mol.inp": hashlib.sha256(b"! first").hexdigest()}
    snapshot.remove()
    assert not os.path.exists(copy) and source.exists()


def test_download_controls_are_this_jobs_and_leave_the_defaults_alone(tmp_path):
    store = JobStore(str(tmp_path))
    callbacks = {
        name: Mock()
        for name in (
            "_on_force_toggled",
            "_on_scan_resources_toggled",
            "_on_template_chosen",
            "_refresh_preview",
        )
    }
    panel = SubmissionResources(store, callbacks)
    try:
        # Off by default: results stay on the host until asked for.
        assert not panel.chk_auto_download.isChecked()
        assert not panel.chk_download_all.isEnabled()
        assert not panel.txt_download_root.isEnabled()
        panel.chk_auto_download.setChecked(True)
        assert panel.chk_download_all.isEnabled()
        assert panel.txt_download_root.isEnabled()
        # The default lives in Settings; ticking it for one job leaves it.
        assert JobStore(str(tmp_path)).get_pref("auto_download") is False
        panel.chk_auto_download.setChecked(False)
        assert not panel.chk_download_all.isEnabled()
    finally:
        shiboken6.delete(panel)


def test_template_switching_preserves_user_edited_fetch_patterns(tmp_path):
    parent = QWidget()
    command = QLineEdit(parent)
    globs = QLineEdit(parent)
    combo = QComboBox(parent)
    templates = SubmissionTemplates(
        JobStore(str(tmp_path)), lambda: [], command, globs, combo, parent
    )
    try:
        templates._apply_template_globs(
            CommandTemplate("first", "mycommand", fetch_globs=("*.out",))
        )
        assert globs.text() == "*.out"
        globs.setText("*.cube, *.xyz")
        templates._apply_template_globs(
            CommandTemplate("next", "mycommand", fetch_globs=("*.log",))
        )
        assert globs.text() == "*.cube, *.xyz"
    finally:
        shiboken6.delete(parent)


def test_collecting_host_fields_does_not_need_a_store_or_network():
    callbacks = {
        name: Mock()
        for name in (
            "_apply_queue_limits",
            "_detect_resources",
            "_on_detect_toggled",
            "_on_pause_toggled",
            "_suggest_local_scheduler",
            "_update_backend_hint",
            "_update_concurrency_row",
        )
    }
    form = HostProfileForm(callbacks)
    try:
        form.txt_name.setText("myhost")
        form.txt_remote_root.setText("/scratch/jobs")
        form.chk_detect_resources.setChecked(True)
        form.spin_runner_cores.setValue(24)
        form.spin_runner_memory.setValue(128)
        host = form._collect(HostProfile())
        assert host.name == "myhost"
        assert host.remote_root == "/scratch/jobs"
        assert host.runner_cores == 0
        assert host.runner_memory_mb == 0
    finally:
        shiboken6.delete(form)
