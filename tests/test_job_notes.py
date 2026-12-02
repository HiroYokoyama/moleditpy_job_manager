"""A job's note: free text kept with it, settable at submission and afterwards."""

from unittest.mock import Mock

import pytest

from job_manager.api_client import JobManagerClient, _submit_fields, build_parser
from job_manager.api_types import ApiError
from job_manager.models import NOTE_MAX, STATE_DONE, Job, validate_note

from .test_api_core import ApiTestCase


@pytest.mark.parametrize("value", ["", "about 2 h", "line one\nline two", "x" * NOTE_MAX])
def test_valid_notes_are_kept_as_given(value):
    assert validate_note(value) == value


def test_no_note_is_an_empty_note():
    assert validate_note(None) == ""


@pytest.mark.parametrize("value", ["x" * (NOTE_MAX + 1), "nul\0byte", 3, ["a"], True])
def test_invalid_notes_are_refused(value):
    with pytest.raises(ValueError, match="note|Note"):
        validate_note(value)


def test_a_job_without_a_note_reads_back_from_an_older_record():
    record = Job(name="example").to_dict()
    record.pop("note")
    assert Job.from_dict(record).note == ""


class TestNoteApi(ApiTestCase):
    def test_submit_passes_the_note_on(self):
        self.post("/jobs", **self.submit_body(note="about 2 h"))
        assert self.service.submitted[-1][4]["note"] == "about 2 h"

    def test_submit_without_a_note_passes_an_empty_one(self):
        self.post("/jobs", **self.submit_body())
        assert self.service.submitted[-1][4]["note"] == ""

    def test_submit_refuses_an_invalid_note(self):
        for value in ("x" * (NOTE_MAX + 1), 7, "a\0b"):
            with pytest.raises(ApiError) as error:
                self.post("/jobs", **self.submit_body(note=value))
            assert error.value.status == 400
        assert not self.service.submitted

    def test_ping_lists_note_as_a_submit_field(self):
        _, data = self.get("/ping")
        assert "note" in data["submit_fields"]

    def test_the_note_of_any_job_can_be_replaced(self):
        job = self.add_job(state=STATE_DONE)
        _, deferred = self.post(f"/jobs/{job.id}/note", note="checked")
        assert deferred.wait(0)["job"]["note"] == "checked"

    def test_a_note_change_needs_the_note_field(self):
        job = self.add_job()
        with pytest.raises(ApiError) as error:
            self.post(f"/jobs/{job.id}/note")
        assert error.value.status == 400
        with pytest.raises(ApiError) as error:
            self.post(f"/jobs/{job.id}/note", note="x" * (NOTE_MAX + 1))
        assert error.value.status == 400

    def test_a_refused_note_change_reports_the_error(self):
        job = self.add_job()
        self.service.fail_with = "This Job Server does not accept notes; update it to 1.8 or later"
        _, deferred = self.post(f"/jobs/{job.id}/note", note="x")
        with pytest.raises(ApiError, match="does not accept notes"):
            deferred.wait(0)


def test_client_and_cli_send_the_note():
    client = JobManagerClient(url="http://127.0.0.1:1", token="test")
    client.request = Mock(return_value={"job": {}})
    client.set_note("job1", "about 2 h")
    client.request.assert_called_once_with("POST", "jobs/job1/note", body={"note": "about 2 h"})
    args = build_parser().parse_args(["submit", "--host", "myhost", "--note", "about 2 h"])
    assert _submit_fields(args)["note"] == "about 2 h"
    args = build_parser().parse_args(["note", "job1", ""])
    assert (args.subcommand, args.job_id, args.text) == ("note", "job1", "")
