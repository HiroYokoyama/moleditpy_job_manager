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
