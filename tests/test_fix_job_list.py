"""The job list: changes while a transfer runs, settings types, CSV cells."""

from __future__ import annotations

import csv
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from job_manager.models import STATE_DOWNLOADING, STATE_UPLOADING, Job
from job_manager.store import JobStore

from .fakes import make_job


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fix_store_")


class TestChangingTheListMidTransfer(StoreCase):
    def test_switching_away_and_back_leaves_an_upload_alone(self):
        store = JobStore(self.tmp)
        uploading = make_job(id="u", state=STATE_UPLOADING)
        store.add_job(uploading)
        other = os.path.join(self.tmp, "other.pmejbs")
        store.write_job_list(other, [make_job(id="x")])
        with self.assertRaises(OSError):
            store.use_jobs_file(other)
        self.assertIs(store.jobs.get("u"), uploading)
        self.assertEqual(uploading.state, STATE_UPLOADING)

    def test_clearing_keeps_a_download_tracked(self):
        store = JobStore(self.tmp)
        store.add_job(make_job(id="d", state=STATE_DOWNLOADING))
        with self.assertRaises(OSError):
            store.clear_jobs()
        self.assertIn("d", store.jobs)

    def test_both_work_once_transfers_are_over(self):
        store = JobStore(self.tmp)
        store.add_job(make_job(id="a"))
        other = os.path.join(self.tmp, "other.pmejbs")
        store.write_job_list(other, [make_job(id="x")])
        self.assertEqual(store.use_jobs_file(other), 1)
        self.assertEqual(store.clear_jobs()[1], 1)


class TestALegacyListOpenedBySecondWindow(StoreCase):
    def write_legacy_list(self):
        path = os.path.join(self.tmp, "jobs.json")
        record = make_job(id="u", state=STATE_UPLOADING).to_dict()
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"version": 2, "jobs": [record]}, handle)

    def test_another_windows_upload_is_not_declared_failed(self):
        self.write_legacy_list()
        with patch("job_manager.instances.live_instances", return_value=[{"pid": 1}]):
            store = JobStore(self.tmp)
        self.assertTrue(store.jobs_path.endswith("jobs.json"))
        self.assertEqual(store.jobs["u"].state, STATE_UPLOADING)

    def test_a_crash_is_still_settled_when_nothing_else_runs(self):
        self.write_legacy_list()
        with patch("job_manager.instances.live_instances", return_value=[]):
            store = JobStore(self.tmp)
        self.assertNotEqual(store.jobs["u"].state, STATE_UPLOADING)


class TestSettingsNumbers(StoreCase):
    def test_a_number_written_as_text_is_read_as_a_number(self):
        with open(os.path.join(self.tmp, "settings.json"), "w", encoding="utf-8") as handle:
            json.dump({"prefs": {"prune_days": "30", "poll_interval": "45.5"}}, handle)
        store = JobStore(self.tmp)
        self.assertEqual(store.prefs["prune_days"], 30)
        self.assertIsInstance(store.prefs["prune_days"], int)
        self.assertEqual(store.prefs["poll_interval"], 45.5)
        self.assertEqual(store.prune(), 0)


class TestCsvCells(StoreCase):
    def test_every_free_text_column_is_defused(self):
        store = JobStore(self.tmp)
        job = Job(id="=HYPERLINK(1)", name="n", scheduler="+cmd", state="@SUM(1)")
        store.jobs[job.id] = job
        path = os.path.join(self.tmp, "out.csv")
        store.export_jobs_csv(path)
        with open(path, encoding="utf-8", newline="") as handle:
            row = list(csv.reader(handle))[1]
        self.assertEqual(row[0], "'=HYPERLINK(1)")
        self.assertEqual(row[3], "'+cmd")
        self.assertEqual(row[5], "'@SUM(1)")
