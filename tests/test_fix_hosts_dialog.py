"""A Job Server URL that does not validate must not trap the Hosts dialog."""

from __future__ import annotations

from unittest.mock import patch

import pytest

pytest.importorskip("PySide6.QtWidgets")
from PySide6.QtWidgets import QMessageBox  # noqa: E402

from job_manager.hosts_dialog import HostsDialog  # noqa: E402
from job_manager.models import HostProfile, Job  # noqa: E402
from job_manager.service import JobService  # noqa: E402
from job_manager.store import JobStore  # noqa: E402

from .test_poller import SyncPool  # noqa: E402

GOOD = "https://compute.example.org"
BAD = "http://example.org"


@pytest.fixture
def dialog(tmp_path):
    store = JobStore(str(tmp_path))
    host = HostProfile(
        name="example",
        backend="job_server",
        server_url=GOOD,
        scheduler="shell",
        load_profile=False,
    )
    store.add_host(host)
    service = JobService(store)
    service.pool = service.poller.pool = SyncPool()
    with patch("job_manager.server_backend.client_available", return_value=True):
        window = HostsDialog(service)
        window.show()
        yield window, store, host
        window.hide()
        window.deleteLater()
    service.shutdown()


def test_save_refuses_and_leaves_the_stored_profile_alone(dialog):
    window, store, host = dialog
    window.profile_form.txt_server_url.setText(BAD)
    window.txt_name.setText("renamed")
    with patch("job_manager.hosts_dialog.QMessageBox.warning") as warned:
        assert window._save_current() is None
    assert warned.call_count == 1
    stored = store.hosts[host.id]
    assert stored.server_url == GOOD
    assert stored.name == "example"


@pytest.mark.parametrize("answer, saved", [("No", False), ("Yes", True)])
def test_moving_the_root_under_unfinished_jobs_asks_first(tmp_path, answer, saved):
    store = JobStore(str(tmp_path))
    host = HostProfile(
        name="example",
        backend="local",
        scheduler="shell",
        concurrency_mode="runner",
        remote_root="~/old",
    )
    store.add_host(host)
    store.add_job(Job(name="opt", host_id=host.id, remote_job_id="q1", state="RUNNING"))
    service = JobService(store)
    service.pool = service.poller.pool = SyncPool()
    window = HostsDialog(service)
    try:
        button = getattr(QMessageBox.StandardButton, answer)
        with patch("job_manager.hosts_dialog.QMessageBox.question", return_value=button) as asked:
            window.txt_name.setText("renamed")
            assert window._save_current() is not None
            asked.assert_not_called()
            window.profile_form.txt_remote_root.setText("~/new")
            assert (window._save_current() is not None) is saved
            asked.assert_called_once()
        assert store.hosts[host.id].remote_root == ("~/new" if saved else "~/old")
    finally:
        window.deleteLater()
        service.shutdown()


def test_the_window_can_still_be_closed_with_discard(dialog):
    window, _store, _host = dialog
    window.profile_form.txt_server_url.setText(BAD)
    assert window._is_dirty()
    with patch(
        "job_manager.hosts_dialog.QMessageBox.question",
        return_value=QMessageBox.StandardButton.Discard,
    ):
        window.reject()
    assert not window.isVisible()


def test_choosing_save_on_close_keeps_the_window_open(dialog):
    window, store, host = dialog
    window.profile_form.txt_server_url.setText(BAD)
    with (
        patch(
            "job_manager.hosts_dialog.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Save,
        ),
        patch("job_manager.hosts_dialog.QMessageBox.warning"),
    ):
        window.reject()
    assert window.isVisible()
    assert store.hosts[host.id].server_url == GOOD


def test_test_connection_reports_instead_of_raising(dialog):
    window, store, host = dialog
    window.profile_form.txt_server_url.setText(BAD)
    with patch("job_manager.hosts_dialog.QMessageBox.warning"):
        window._test_connection()
    assert "HTTPS" in window.lbl_test.text() or "http" in window.lbl_test.text().lower()
    assert store.hosts[host.id].server_url == GOOD


def test_export_reports_instead_of_raising(dialog):
    window, _store, _host = dialog
    window.profile_form.txt_server_url.setText(BAD)
    with (
        patch("job_manager.hosts_dialog.QMessageBox.warning") as warned,
        patch("job_manager.hosts_dialog.HostExportDialog") as export,
    ):
        window._export_host()
    assert warned.call_count == 1
    export.assert_not_called()


def test_add_asks_before_dropping_unsaved_edits(dialog):
    window, store, host = dialog
    window.txt_name.setText("edited")
    with patch(
        "job_manager.hosts_dialog.QMessageBox.question",
        return_value=QMessageBox.StandardButton.Cancel,
    ) as asked:
        window._add_host()
    assert asked.call_count == 1
    assert [h.name for h in store.host_list()] == ["example"]
    assert window.txt_name.text() == "edited"


def test_add_can_save_the_edits_first(dialog):
    window, store, host = dialog
    window.txt_name.setText("edited")
    with patch(
        "job_manager.hosts_dialog.QMessageBox.question",
        return_value=QMessageBox.StandardButton.Save,
    ):
        window._add_host()
    assert sorted(h.name for h in store.host_list()) == ["edited", "new host"]


@pytest.mark.parametrize(
    "fields, config",
    [
        ({"jump_host": "bastion.example.org"}, {}),
        ({"ssh_options": ["ProxyJump=bastion.example.org"]}, {}),
        ({}, {"proxyjump": "bastion.example.org"}),
        ({}, {"proxycommand": "ssh -W %h:%p bastion.example.org"}),
    ],
)
def test_a_host_behind_a_jump_host_is_sent_to_a_terminal(dialog, fields, config):
    window, _store, _host = dialog
    host = HostProfile(name="inner", hostname="inner.example.org", **fields)
    with (
        patch("job_manager.transport.paramiko_backend.PARAMIKO_AVAILABLE", True),
        patch("job_manager.transport.paramiko_backend.ssh_config_for", return_value=config),
        patch("job_manager.hosts_dialog.QMessageBox.information") as told,
        patch("job_manager.hosts_dialog.run_async") as read,
    ):
        window._offer_trust(host)
    assert told.call_count == 1
    read.assert_not_called()


def test_a_direct_host_has_its_key_read(dialog):
    window, _store, _host = dialog
    host = HostProfile(name="direct", hostname="direct.example.org")
    with (
        patch("job_manager.transport.paramiko_backend.PARAMIKO_AVAILABLE", True),
        patch("job_manager.transport.paramiko_backend.ssh_config_for", return_value={}),
        patch("job_manager.hosts_dialog.QMessageBox.information") as told,
        patch("job_manager.hosts_dialog.run_async") as read,
    ):
        window._offer_trust(host)
    told.assert_not_called()
    assert read.call_count == 1
