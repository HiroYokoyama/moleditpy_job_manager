"""Holding a job the Job Server no longer has."""

from __future__ import annotations

import unittest

import pytest


class TestHoldingAJobTheServerNoLongerHas(unittest.TestCase):
    def test_it_says_the_job_is_gone_not_that_the_server_is_old(self):
        pytest.importorskip("cryptography")
        from job_manager.job_server_client.client import ClientError
        from job_manager.models import Job
        from job_manager.server_backend import JobServerBackend

        class Missing:
            def request(self, method, path, body=None):
                raise ClientError(404, {"code": "job_missing", "message": "Job not found"})

        backend = object.__new__(JobServerBackend)
        backend.client = Missing()
        with pytest.raises(ValueError, match="no longer exists"):
            backend.hold(Job(id="a", remote_job_id="s1", state="PENDING"), True)
