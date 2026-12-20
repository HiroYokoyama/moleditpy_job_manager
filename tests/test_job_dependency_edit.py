"""Editing and clearing a Job Server job's after_job dependency from Job Manager."""

from __future__ import annotations

import pytest

# JobService and the dialog pull in Qt; the no-Qt CI job must skip this file.
pytest.importorskip("PySide6.QtWidgets", reason="PySide6 is not installed")

from PySide6.QtWidgets import QApplication  # noqa: E402

from job_manager.models import (  # noqa: E402
    BACKEND_JOB_SERVER,
    STATE_BLOCKED,
    STATE_PENDING,
    STATE_RUNNING,
    HostProfile,
    Job,
)
from job_manager.server_backend import JobServerBackend  # noqa: E402
from job_manager.service import JobService  # noqa: E402
from job_manager.store import JobStore  # noqa: E402


@pytest.fixture
def qapp():
    # pytest-qt is not a CI dependency, so provide the app here.
    return QApplication.instance() or QApplication([])


def _make_server_host(store: JobStore) -> HostProfile:
    host = HostProfile(
        id="srv1",
        name="Lab Server",
        backend=BACKEND_JOB_SERVER,
        server_url="http://127.0.0.1:8766",
    )
    store.hosts[host.id] = host
    return host


def _make_job(host: HostProfile, local_id: str, remote_id: str, **extra) -> Job:
    return Job(
        id=local_id,
        name=extra.pop("name", local_id),
        host_id=host.id,
        host_name=host.name,
        scheduler=host.scheduler,
        remote_job_id=remote_id,
        server_job_id=remote_id,
        state=extra.pop("state", STATE_PENDING),
        **extra,
    )


def test_server_backend_set_dependency_posts_and_handles_old_server(monkeypatch):
    host = HostProfile(
        id="srv1",
        name="Lab Server",
        backend=BACKEND_JOB_SERVER,
        server_url="http://127.0.0.1:8766",
    )
    job = _make_job(host, "j2", "uuid-2")
    sent = []

    class FakeClient:
        def request(self, method, path, body=None):
            sent.append((method, path, body))
            return {}

    backend = JobServerBackend.__new__(JobServerBackend)
    backend.host = host
    backend.client = FakeClient()

    assert backend.set_dependency(job, "uuid-1", chain_any=True) is True
    assert sent[-1] == (
        "POST",
        "/jobs/uuid-2/dependency",
        {"after_job": "uuid-1", "chain_any": True},
    )

    assert backend.set_dependency(job, "", chain_any=True) is True
    assert sent[-1] == (
        "POST",
        "/jobs/uuid-2/dependency",
        {"after_job": None, "chain_any": False},
    )


def test_server_backend_set_dependency_reports_old_server_and_409():
    from job_manager.job_server_client.client import ClientError

    host = HostProfile(
        id="srv1",
        name="Lab Server",
        backend=BACKEND_JOB_SERVER,
        server_url="http://127.0.0.1:8766",
    )
    job = _make_job(host, "j2", "uuid-2")

    class ConflictClient:
        def request(self, method, path, body=None):
            raise ClientError(409, {"message": "not pending", "code": "job_not_pending"})

    backend = JobServerBackend.__new__(JobServerBackend)
    backend.host = host
    backend.client = ConflictClient()
    assert backend.set_dependency(job, "uuid-1") is False

    class OldServerClient:
        def request(self, method, path, body=None):
            if path == "/capabilities":
                return {"features": ["dependencies"]}
            raise ClientError(404, {"message": "not found", "code": "http_error"})

    backend.client = OldServerClient()
    with pytest.raises(ValueError, match="too old to edit dependencies"):
        backend.set_dependency(job, "uuid-1")


def test_service_set_dependency_updates_store_and_rejects_cycles(tmp_path, monkeypatch, qapp):
    store = JobStore(tmp_path)
    host = _make_server_host(store)
    j1 = _make_job(host, "j1", "uuid-1", name="opt")
    j2 = _make_job(host, "j2", "uuid-2", name="freq", state=STATE_BLOCKED, after_job_id="j1")
    store.jobs[j1.id] = j1
    store.jobs[j2.id] = j2

    service = JobService(store)
    calls = []

    class FakeBackend:
        def set_dependency(self, job, after_server_id, chain_any=False):
            calls.append((job.remote_job_id, after_server_id, chain_any))
            return True

    monkeypatch.setattr("job_manager.server_backend.backend_for", lambda _h: FakeBackend())
    monkeypatch.setattr(
        "job_manager.service.run_async",
        lambda _pool, work, on_success=None, on_error=None, owner=None: on_success(work()),
    )

    errors = []
    # Cycle check: j1 cannot wait for j2 while j2 waits for j1.
    service.set_dependency(j1, j2, on_error=errors.append)
    assert errors and "cycle" in errors[0].lower()
    assert calls == []

    # Clearing dependency unblocks j2 and updates store.
    done = []
    service.set_dependency(j2, None, chain_any=False, on_done=lambda j, ok: done.append((j, ok)))
    assert calls == [("uuid-2", "", False)]
    assert done == [(j2, True)]
    assert j2.after_job_id == ""
    assert j2.chain_any is False
    assert j2.state == STATE_PENDING

    # Running jobs cannot change dependency.
    j1.state = STATE_RUNNING
    assert "Only waiting jobs" in service.dependency_refusal(j1)


def test_jobs_dialog_dependency_action_opens_dialog_and_calls_service(tmp_path, monkeypatch, qapp):
    from PySide6.QtWidgets import QCheckBox, QComboBox, QDialog
    from job_manager.jobs_dialog import JobsDialog

    store = JobStore(tmp_path)
    host = _make_server_host(store)
    j1 = _make_job(host, "j1", "uuid-1", name="opt", state=STATE_RUNNING)
    j2 = _make_job(host, "j2", "uuid-2", name="freq", state=STATE_PENDING)
    store.jobs[j1.id] = j1
    store.jobs[j2.id] = j2

    service = JobService(store)
    dialog = JobsDialog(service)
    try:
        assert "dependency" in dialog.job_actions
        assert dialog.job_actions["dependency"] in dialog._job_menu_actions

        monkeypatch.setattr(dialog, "selected_job", lambda: j2)
        monkeypatch.setattr(dialog, "_has_credentials", lambda _job: True)
        dialog._update_actions()
        assert dialog.job_actions["dependency"].isEnabled()

        recorded = []
        monkeypatch.setattr(
            service,
            "set_dependency",
            lambda job, after_job, chain_any=False, on_done=None, on_error=None, owner=None: (
                recorded.append((job.id, after_job.id if after_job else "", chain_any)),
                on_done(job, True) if on_done else None,
            ),
        )

        def fake_exec(dlg):
            combo = dlg.findChild(QComboBox)
            checkbox = dlg.findChild(QCheckBox)
            assert combo is not None and checkbox is not None
            assert not checkbox.isEnabled()
            combo.setCurrentIndex(1)
            assert checkbox.isEnabled()
            checkbox.setChecked(True)
            return QDialog.DialogCode.Accepted

        monkeypatch.setattr(QDialog, "exec", fake_exec)
        dialog._dependency_selected()
        assert recorded == [("j2", "j1", True)]
    finally:
        dialog.close()


def test_local_api_dependency_route_sets_and_clears(tmp_path, monkeypatch, qapp):
    from job_manager.api_core import JobApi

    store = JobStore(tmp_path)
    host = _make_server_host(store)
    j1 = _make_job(host, "j1", "uuid-1", name="opt")
    j2 = _make_job(host, "j2", "uuid-2", name="freq")
    store.jobs[j1.id] = j1
    store.jobs[j2.id] = j2

    service = JobService(store)
    sent = []

    class FakeBackend:
        def set_dependency(self, job, after_server_id, chain_any=False):
            sent.append((job.remote_job_id, after_server_id, chain_any))
            return True

    monkeypatch.setattr("job_manager.server_backend.backend_for", lambda _h: FakeBackend())
    monkeypatch.setattr(
        "job_manager.service.run_async",
        lambda _pool, work, on_success=None, on_error=None, owner=None: on_success(work()),
    )

    router = JobApi(service)
    status, deferred = router.handle(
        "POST", "/api/v1/jobs/j2/dependency", {}, {"after_job": "j1", "chain_any": True}
    )
    assert status == 200
    payload = deferred.wait(timeout=2.0)
    assert payload["updated"] is True
    assert payload["job"]["after_job_id"] == "j1"
    assert sent == [("uuid-2", "uuid-1", True)]

    status, deferred = router.handle("POST", "/api/v1/jobs/j2/dependency", {}, {"after_job": ""})
    assert status == 200
    payload = deferred.wait(timeout=2.0)
    assert payload["job"]["after_job_id"] == ""
    assert sent[-1] == ("uuid-2", "", False)


def test_server_backend_set_dependency_error_branches(tmp_path):
    from job_manager.job_server_client.client import ClientError
    from job_manager.server_backend import JobServerBackend

    store = JobStore(tmp_path)
    host = _make_server_host(store)
    job = _make_job(host, "j2", "uuid-2", name="freq")

    class FakeClient:
        def __init__(self, exc, features=()):
            self.exc = exc
            self.features = list(features)

        def request(self, method, path, body=None):
            if method == "GET" and path == "/capabilities":
                return {"features": self.features}
            raise self.exc

    def run_with(status, body=None, features=()):
        payload = {"message": "err", **(body or {})}
        backend = JobServerBackend.__new__(JobServerBackend)
        backend.host = host
        backend.client = FakeClient(ClientError(status, payload), features)
        return backend.set_dependency(job, "uuid-1", chain_any=True)

    assert run_with(409) is False

    with pytest.raises(ValueError, match="no longer exists"):
        run_with(404, {"code": "job_missing"})

    with pytest.raises(ValueError, match="predecessor job was not found"):
        run_with(404, {"code": "dependency_missing"})

    with pytest.raises(ValueError, match="too old to edit dependencies"):
        run_with(405, {}, features=())

    with pytest.raises(ValueError, match="err"):
        run_with(404, {}, features=("edit_dependencies",))

    with pytest.raises(ValueError, match="err"):
        run_with(422)

    with pytest.raises(ValueError, match="owner or a Job Server administrator"):
        run_with(403)

    with pytest.raises(ClientError):
        run_with(500)


def test_local_api_dependency_validation_and_conflict(tmp_path, monkeypatch, qapp):
    from job_manager.api_core import ApiError, JobApi

    store = JobStore(tmp_path)
    host = _make_server_host(store)
    j1 = _make_job(host, "j1", "uuid-1", name="opt", state=STATE_RUNNING)
    j2 = _make_job(host, "j2", "uuid-2", name="freq", state=STATE_PENDING)
    store.jobs[j1.id] = j1
    store.jobs[j2.id] = j2
    service = JobService(store)
    router = JobApi(service)

    with pytest.raises(ApiError) as exc_refusal:
        router.dependency("j1", {"after_job": ""})
    assert exc_refusal.value.status == 409

    with pytest.raises(ApiError) as exc_after:
        router.dependency("j2", {"after_job": 123})
    assert exc_after.value.status == 400

    with pytest.raises(ApiError) as exc_chain:
        router.dependency("j2", {"after_job": "j1", "chain_any": "yes"})
    assert exc_chain.value.status == 400

    monkeypatch.setattr(
        service,
        "set_dependency",
        lambda job, after_job, chain_any=False, on_done=None, on_error=None, owner=None: on_done(
            job, False
        ),
    )
    deferred = router.dependency("j2", {"after_job": "j1"})
    with pytest.raises(ApiError) as exc_conflict:
        deferred.wait(timeout=2.0)
    assert exc_conflict.value.status == 409


def test_cli_after_subcommand_human_and_json(monkeypatch, capsys):
    from job_manager import api_client

    calls = []

    class FakeClient:
        def set_dependency(self, job_id, after_job, chain_any=False):
            calls.append((job_id, after_job, chain_any))
            return {
                "updated": True,
                "job": {"id": job_id, "name": "freq", "state": "PENDING", "host_name": "srv"},
            }

    monkeypatch.setattr(api_client, "JobManagerClient", lambda **_kw: FakeClient())
    assert api_client.main(["after", "j2", "j1", "--chain-any"]) == 0
    assert "freq" in capsys.readouterr().out
    assert api_client.main(["--json", "after", "j2"]) == 0
    assert '"updated": true' in capsys.readouterr().out
    assert calls == [("j2", "j1", True), ("j2", "", False)]
