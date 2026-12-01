"""A Job Server's policy page, and the mark on jobs submitted through the Local API.

Runs on the CI job that installs only pytest, like test_api_core.
"""

import os
import shutil
import tempfile
import unittest

from job_manager import api_core, store
from job_manager.api_core import ApiError, Deferred, JobApi
from job_manager.job_server_client.client import ClientError
from job_manager.models import HostProfile, Job
from job_manager.server_backend import JobServerBackend

from .api_support import FakeService

DIGEST = "a" * 64


class PolicyRouteCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp(prefix="jm_policy_")
        self.addCleanup(shutil.rmtree, self.directory, ignore_errors=True)
        self.store = store.JobStore(self.directory)
        self.server = self.store.add_host(
            HostProfile(name="myserver", backend="job_server", server_url="https://myhost:8767")
        )
        self.shell = self.store.add_host(HostProfile(name="mybox", hostname="myhost"))
        self.service = FakeService(self.store)
        self.api = JobApi(self.service)

    def call(self, method, path, body=None):
        status, payload = self.api.handle(method, api_core.API_PREFIX + path, {}, body)
        if isinstance(payload, Deferred):
            payload = payload.wait(1)
        return status, payload

    def test_reading_the_policy_asks_the_server(self):
        self.service.answers["policy"] = {"enabled": True, "sha256": DIGEST, "text": "Rules"}
        _, reply = self.call("GET", f"/hosts/{self.server.id}/policy")
        assert reply["sha256"] == DIGEST
        assert self.service.policy_calls == [(self.server.id, None)]

    def test_a_confirmation_carries_the_digest(self):
        self.call("POST", f"/hosts/{self.server.id}/policy", {"sha256": DIGEST.upper()})
        assert self.service.policy_calls == [(self.server.id, DIGEST)]

    def test_a_malformed_digest_is_refused_here(self):
        with self.assertRaises(ApiError) as error:
            self.call("POST", f"/hosts/{self.server.id}/policy", {"sha256": "abc"})
        assert error.exception.status == 400
        assert not getattr(self.service, "policy_calls", [])

    def test_only_a_job_server_has_a_policy(self):
        with self.assertRaises(ApiError) as error:
            self.call("GET", f"/hosts/{self.shell.id}/policy")
        assert error.exception.status == 409

    def test_the_route_is_listed(self):
        _, ping = self.call("GET", "/ping")
        assert any("/hosts/{id}/policy" in route for route in map(str, ping["routes"]))

    def test_api_submissions_are_marked(self):
        handle, path = tempfile.mkstemp(suffix=".inp", dir=self.directory)
        os.close(handle)
        self.call("POST", "/jobs", {"host": self.shell.id, "command": "mycommand", "files": [path]})
        assert self.service.submitted[-1][-1]["via_api"] is True


class Recorder:
    """A client that records each request and answers a reservation."""

    def __init__(self, fail=None):
        self.calls, self.fail = [], fail

    def request(self, method, path, body=None, headers=None, authenticated=True, binary=False):
        self.calls.append((method, path, dict(headers or {})))
        if self.fail:
            raise self.fail
        return {"id": "job", "enabled": False}

    def submit(self, spec, files=None, idempotency_key=None):
        self.request("POST", "/jobs", spec, headers={"Idempotency-Key": "k"})
        self.request("GET", "/jobs/job/uploads")
        return {"id": "job"}


def backend(client):
    made = object.__new__(JobServerBackend)
    made.client = client
    return made


def test_only_the_reservation_of_an_api_job_carries_the_origin():
    client = Recorder()
    backend(client)._submit_marked(Job(submitted_via_api=True), {}, {}, "k")
    (_, _, reserve), (_, _, upload) = client.calls
    assert reserve == {"Idempotency-Key": "k", "X-Job-Origin": "local-api"}
    assert "X-Job-Origin" not in upload
    assert "request" not in vars(client)  # the wrapper is gone afterwards


def test_a_dialog_job_carries_no_origin():
    client = Recorder()
    backend(client)._submit_marked(Job(), {}, {}, "k")
    assert all("X-Job-Origin" not in headers for _, _, headers in client.calls)


def test_a_server_from_before_policy_pages_has_none():
    assert backend(Recorder(ClientError(404, {}))).policy() == {"enabled": False}


def test_a_confirmation_posts_the_digest():
    client = Recorder()
    backend(client).acknowledge_policy(DIGEST)
    assert client.calls == [("POST", "/policy/ack", {})]


def test_old_job_records_read_as_not_from_the_api():
    assert Job.from_dict({"id": "x"}).submitted_via_api is False
