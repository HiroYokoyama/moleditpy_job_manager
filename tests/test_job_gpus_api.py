"""A script can ask for GPUs, as the submit window can."""

import pytest

from job_manager.api_client import _submit_fields, build_parser
from job_manager.api_types import ApiError
from job_manager.models import MODE_RUNNER, SCHEDULER_SHELL

from .test_api_core import ApiTestCase


class TestGpusApi(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.host.scheduler = SCHEDULER_SHELL
        self.host.concurrency_mode = MODE_RUNNER
        self.host.runner_detect = False
        self.host.runner_gpus = 1

    def test_ping_lists_the_field(self):
        _, data = self.get("/ping")
        assert "gpus" in data["submit_fields"]

    def test_submit_carries_gpus_to_the_preset(self):
        self.post("/jobs", **self.submit_body(gpus=1, cpus_per_task=0))
        preset = self.service.submitted[-1][1]
        assert preset.gpus == 1
        assert preset.cpus_per_task == 0

    def test_no_gpus_by_default(self):
        self.post("/jobs", **self.submit_body())
        assert self.service.submitted[-1][1].gpus == 0

    def test_more_than_the_hosts_budget_is_refused(self):
        with pytest.raises(ApiError) as error:
            self.post("/jobs", **self.submit_body(gpus=2))
        assert error.value.status == 400
        assert "1 to give" in error.value.message
        assert not self.service.submitted

    def test_a_host_without_gpus_refuses_any(self):
        self.host.runner_gpus = 0
        with pytest.raises(ApiError):
            self.post("/jobs", **self.submit_body(gpus=1))
        assert not self.service.submitted

    def test_a_detected_budget_is_not_second_guessed(self):
        self.host.runner_detect = True
        self.host.runner_gpus = 0
        self.post("/jobs", **self.submit_body(gpus=2))
        assert self.service.submitted[-1][1].gpus == 2

    def test_a_cluster_decides_for_itself(self):
        self.host.scheduler = "slurm"
        self.host.runner_gpus = 0
        self.post("/jobs", **self.submit_body(gpus=4))
        assert self.service.submitted[-1][1].gpus == 4

    def test_bad_values_are_refused(self):
        for value in (-1, True, 1.5, "1"):
            with pytest.raises(ApiError) as error:
                self.post("/jobs", **self.submit_body(gpus=value))
            assert error.value.status == 400
        assert not self.service.submitted


class _ServerClient:
    server_id = "server1"

    def __init__(self, features):
        self.features = list(features)
        self.specs = []

    def request(self, method, path, body=None):
        assert path == "/capabilities"
        return {"features": self.features, "execution_os": "linux"}

    def submit(self, spec, uploads, key):
        self.specs.append(spec)
        return {"id": "s1", "owner_id": "u1", "state": "PENDING"}


class TestGpusReachAJobServer(ApiTestCase):
    """The API's preset, handed to the real Job Server backend."""

    def setUp(self):
        super().setUp()
        from job_manager.models import BACKEND_JOB_SERVER

        # As a Job Server profile is stored: "shell" with no GPU budget of its
        # own. The server holds the budget, so the API must not refuse here.
        self.host.backend = BACKEND_JOB_SERVER
        self.host.scheduler = SCHEDULER_SHELL
        self.host.runner_detect = False
        self.host.runner_gpus = 0

    def send(self, features, client=None, **body):
        from job_manager.models import Job
        from job_manager.server_backend import JobServerBackend

        self.post("/jobs", **self.submit_body(cpus_per_task=0, memory="1GB", **body))
        preset = self.service.submitted[-1][1]
        backend = object.__new__(JobServerBackend)
        backend.host = self.host
        backend.client = client or _ServerClient(features)
        job = Job(name="gputest", host_id=self.host.id)
        backend.submit(preset, job, [self.input_path])
        return backend.client.specs

    def test_a_server_gets_the_gpus(self):
        specs = self.send(["gpus"], gpus=1)
        assert specs[-1]["resources"]["gpus"] == 1
        assert specs[-1]["resources"]["cpus_per_task"] == 0
        assert specs[-1]["resources"]["memory_mb"] == 1024

    def test_no_gpus_sends_no_field_to_an_older_server(self):
        specs = self.send([])
        assert "gpus" not in specs[-1]["resources"]

    def test_an_older_server_refuses_before_uploading(self):
        client = _ServerClient([])
        with pytest.raises(ValueError, match="1.10"):
            self.send([], client=client, gpus=1)
        assert client.specs == []


def test_cli_passes_gpus_including_zero():
    args = build_parser().parse_args(
        ["submit", "--host", "myhost", "--command", "true", "--gpus", "1"]
    )
    assert _submit_fields(args)["gpus"] == 1
    args = build_parser().parse_args(
        ["submit", "--host", "myhost", "--command", "true", "--gpus", "0"]
    )
    assert _submit_fields(args)["gpus"] == 0
    args = build_parser().parse_args(["submit", "--host", "myhost", "--command", "true"])
    assert "gpus" not in _submit_fields(args)
