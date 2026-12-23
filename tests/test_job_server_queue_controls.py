"""Hold, force run and priority reach a Job Server job, and 0 cores / 0 memory are allowed."""

import pytest

# The Job Server client is optional; a run without its dependency skips these.
pytest.importorskip("cryptography")

from job_manager.job_server_client.client import ClientError  # noqa: E402
from job_manager.models import BACKEND_JOB_SERVER, HostProfile, Job, SubmitPreset
from job_manager.server_backend import JobServerBackend


class FakeClient:
    def __init__(self, status=None):
        self.calls, self.status = [], status

    def request(self, method, path, body=None):
        self.calls.append((method, path, body))
        if self.status:
            raise ClientError(self.status, {"message": "refused"})
        if path.startswith("/jobs?"):
            return [{"id": "s1", "state": "PENDING", "held": True, "exit_code": None}]
        return {}


def _backend(status=None):
    backend = object.__new__(JobServerBackend)
    backend.client = FakeClient(status)
    return backend


def test_hold_force_and_priority_post_to_the_server():
    backend, job = _backend(), Job(id="a", remote_job_id="s1", state="PENDING")
    assert backend.hold(job, True) and backend.hold(job, False)
    assert backend.force(job) and backend.set_priority(job, 7)
    assert backend.client.calls == [
        ("POST", "/jobs/s1/hold", {"held": True}),
        ("POST", "/jobs/s1/hold", {"held": False}),
        ("POST", "/admin/jobs/s1/force-run", {"force_run": True}),
        ("POST", "/admin/jobs/s1/priority", {"priority": 7}),
    ]


def test_a_job_that_stopped_waiting_is_not_an_error_and_a_refusal_says_why():
    job = Job(id="a", remote_job_id="s1", state="PENDING")
    assert _backend(409).hold(job, True) is False
    with pytest.raises(ValueError, match="administrator"):
        _backend(403).force(job)
    with pytest.raises(ValueError, match="too old"):
        _backend(404).hold(job, True)


def test_a_held_server_job_polls_as_held():
    job = Job(id="a", remote_job_id="s1", state="PENDING")
    assert _backend().poll([job]) == {"a": "HELD"}


def test_the_service_lets_server_jobs_hold_force_and_change_priority():
    from types import SimpleNamespace

    from job_manager.service import JobService

    host = HostProfile(id="h", name="myhost", backend=BACKEND_JOB_SERVER)
    assert host.is_job_server
    service = JobService.__new__(JobService)
    service.store = SimpleNamespace(hosts={"h": host}, jobs={})
    waiting = Job(id="a", name="j", host_id="h", remote_job_id="s1", state="PENDING")
    held = Job(id="b", name="j", host_id="h", remote_job_id="s2", state="HELD")
    assert service.hold_refusal(waiting, True) == ""
    assert service.hold_refusal(held, False) == ""
    assert service.priority_refusal(waiting) == ""
    assert service.force_refusal(waiting) == ""
    assert "release it first" in service.force_refusal(held)


@pytest.mark.parametrize("memory", ["0", "0G", "0.0"])
def test_a_job_server_job_may_reserve_nothing(memory, tmp_path, monkeypatch):
    backend = object.__new__(JobServerBackend)
    sent = {}

    class Client:
        server_id = "server"

        def submit(self, spec, files, key):
            sent.update(spec)
            return {"id": "s1", "owner_id": "u", "state": "PENDING"}

        def request(self, method, path, body=None):
            return {"execution_os": "linux"}

    backend.client = Client()
    backend.host = HostProfile(id="h", name="myhost", backend=BACKEND_JOB_SERVER)
    preset = SubmitPreset(command_template="mycommand", cpus_per_task=0, memory=memory)
    backend.submit(preset, Job(id="a", name="waiter"), [])
    assert sent["resources"]["cpus_per_task"] == 0 and sent["resources"]["memory_mb"] == 0


def test_a_typo_that_reads_as_zero_is_still_refused():
    backend = object.__new__(JobServerBackend)
    backend.host = HostProfile(id="h", name="myhost", backend=BACKEND_JOB_SERVER)
    with pytest.raises(ValueError, match="memory"):
        backend.submit(SubmitPreset(command_template="mycommand", memory="eight"), Job(id="a"), [])


def test_host_status_asks_a_job_server_not_a_shell(monkeypatch):
    from types import SimpleNamespace

    from job_manager import service as service_module
    from job_manager.service import JobService

    host = HostProfile(id="h", name="myhost", backend=BACKEND_JOB_SERVER)
    asked = []

    class Backend:
        client = SimpleNamespace(
            request=lambda method, path: asked.append(path) or {"cpu_percent": 12.5, "pending": 1}
        )

    monkeypatch.setattr("job_manager.server_backend.backend_for", lambda h: Backend())
    monkeypatch.setattr(
        service_module,
        "run_async",
        lambda pool, work, on_success, on_error, **kw: on_success(work()),
    )
    service = JobService.__new__(JobService)
    service.pool = None
    reports = []
    service.host_status(host, reports.append, pytest.fail)
    assert asked == ["/system/resources"]
    assert reports[0]["stats"]["cpu_percent"] == 12.5
    assert reports[0]["server"]["pending"] == 1


def test_backend_set_note_tail_fetch_and_poll_sync(tmp_path):
    from job_manager.job_server_client.client import ClientError
    from job_manager.models import HostProfile, Job
    from job_manager.server_backend import JobServerBackend

    host = HostProfile(id="srv", name="Server", backend="job_server", server_url="https://srv")
    input_file = tmp_path / "water.inp"
    input_file.write_text("input", encoding="utf-8")
    job = Job(
        id="j1",
        host_id=host.id,
        host_name=host.name,
        name="water",
        remote_job_id="uuid-1",
        after_job_id="prev",
        chain_any=True,
        input_files=[str(input_file)],
    )

    class FakeClient:
        def __init__(self):
            self.features = []
            self.note_exc = None
            self.hold_exc = None
            self.downloaded = []
            self.fail_meta = False

        def request(self, method, path, body=None, headers=None, binary=False):
            if method == "GET" and path == "/capabilities":
                return {"features": self.features}
            if method == "POST" and path.endswith("/note"):
                if self.note_exc:
                    raise self.note_exc
                return {}
            if method == "POST" and path.endswith("/hold"):
                if self.hold_exc:
                    raise self.hold_exc
                return {}
            if method == "GET" and path.endswith("/log?limit=1"):
                return {"size": 100}
            if method == "GET" and "/log?offset=" in path:
                return {"text": "line1\nline2\nline3\n"}
            if method == "GET" and path.endswith("/files?digest=0"):
                return [
                    {"path": ".moleditpy_server_job.json", "size": 10},
                    {"path": "water.inp", "size": 5},
                    {"path": "water.out", "size": 12},
                    {"path": "empty.txt", "size": 0},
                ]
            if method == "GET" and path.endswith("/files/water.out") and binary:
                return b"a\nb\nc\n"
            if method == "GET" and path.startswith("/jobs?limit="):
                return [
                    {
                        "id": "uuid-1",
                        "state": "PENDING",
                        "held": False,
                        "exit_code": None,
                        "reason": "",
                        "queue_ahead": 2,
                        "spec": {"note": "from server", "after_job": None, "chain_any": False},
                    }
                ]
            return {}

        def download(self, job_id, relative, target):
            if self.fail_meta and relative.startswith("."):
                raise RuntimeError("old server")
            self.downloaded.append((job_id, relative, str(target)))
            if relative == "water.inp":
                with open(target, "w", encoding="utf-8") as handle:
                    handle.write("input")

    client = FakeClient()
    backend = JobServerBackend.__new__(JobServerBackend)
    backend.host = host
    backend.client = client

    # set_note error branches
    client.note_exc = ClientError(404, {"message": "not found"})
    client.features = []
    with pytest.raises(ValueError, match="does not accept notes"):
        backend.set_note(job, "hi")
    client.features = ["job_notes"]
    with pytest.raises(ValueError, match="no longer exists"):
        backend.set_note(job, "hi")
    client.note_exc = ClientError(500, {"message": "boom"})
    with pytest.raises(ClientError):
        backend.set_note(job, "hi")

    # _waiting_change 404 job_missing and 500 re-raise
    client.hold_exc = ClientError(404, {"code": "job_missing", "message": "gone"})
    with pytest.raises(ValueError, match="no longer exists"):
        backend.hold(job, True)
    client.hold_exc = ClientError(500, {"message": "boom"})
    with pytest.raises(ClientError):
        backend.hold(job, True)

    # tail and tail_file
    assert backend.tail(job, lines=2) == "line2\nline3"
    assert backend.tail_file(job, "job.log", lines=1) == "line3"
    assert backend.tail_file(job, "empty.txt") == ""
    assert backend.tail_file(job, "water.out", lines=2) == "b\nc"
    with pytest.raises(ValueError, match="not in the server manifest"):
        backend.tail_file(job, "missing.out")

    # fetch: metadata error ignored, protected input not overwritten, pattern respected
    client.fail_meta = True
    fetched = backend.fetch(job, tmp_path, ["*.inp", "*.out"])
    assert str(tmp_path / "water.inp") in fetched
    assert str(tmp_path / "water.out") in fetched
    # The input is compared with the server's copy and never written over.
    assert all(target != str(input_file) for _, _, target in client.downloaded)
    assert str(input_file) in fetched
    assert any(rel == "water.out" for _, rel, _ in client.downloaded)

    # poll syncs remote note (with history) and cleared after_job
    states = backend.poll([job])
    assert states == {"j1": "PENDING"}
    assert job.note == "from server"
    assert job.note_history[-1]["source"] == "Job Server"
    assert job.after_job_id == ""
    assert job.chain_any is False
