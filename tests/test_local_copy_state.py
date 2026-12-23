"""Whose download a local file is, by the size and time it was written with."""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest

from job_manager.models import Job
from job_manager.result_files import (
    LOCAL_CHANGED,
    LOCAL_OTHER,
    LOCAL_OWN,
    downloads_of_others,
    file_stamp,
    local_copy_state,
    local_key,
)


class TestLocalCopyState(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="replaced_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.path = os.path.join(self.tmp, "mol.out")

    def write(self, text, at):
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.utime(self.path, (at, at))

    def download(self, job, text, at, stamped=True):
        self.write(text, at)
        job.downloaded_files = [self.path]
        if stamped:
            job.download_stamps = {local_key(self.path): file_stamp(self.path)}

    def state(self, job, *others):
        return local_copy_state(job, self.path, downloads_of_others(job, [job, *others]))

    def test_the_later_download_owns_the_file(self):
        first, second = Job(id="a"), Job(id="b")
        self.download(first, "B3LYP", 1000)
        self.assertEqual(self.state(first, second), LOCAL_OWN)
        self.download(second, "PBE0", 2000)
        self.assertEqual(self.state(first, second), LOCAL_OTHER)
        self.assertEqual(self.state(second, first), LOCAL_OWN)
        # Downloaded again for the first job: now it is the second's that is gone.
        self.download(first, "B3LYP", 3000)
        self.assertEqual(self.state(first, second), LOCAL_OWN)
        self.assertEqual(self.state(second, first), LOCAL_OTHER)

    def test_two_results_of_one_size_written_together(self):
        first, second = Job(id="a"), Job(id="b")
        self.download(first, "same", 1000.0)
        self.download(second, "size", 1000.5)
        self.assertEqual(self.state(first, second), LOCAL_OTHER)
        self.assertEqual(self.state(second, first), LOCAL_OWN)

    def test_a_changed_file_nobody_claims(self):
        job = Job(id="a")
        self.download(job, "B3LYP", 1000)
        self.write("something else", 5000)
        self.assertEqual(self.state(job), LOCAL_CHANGED)

    def test_a_time_rounded_by_the_file_system_is_no_change(self):
        job = Job(id="a")
        self.download(job, "B3LYP", 1001.4)
        os.utime(self.path, (1000, 1000))
        self.assertEqual(self.state(job), LOCAL_OWN)

    def test_downloads_from_before_stamps_go_by_which_job_ended_last(self):
        first, second = Job(id="a", finished_at=100.0), Job(id="b", finished_at=200.0)
        self.download(first, "B3LYP", 1000, stamped=False)
        self.download(second, "PBE0", 2000, stamped=False)
        self.assertEqual(self.state(first, second), LOCAL_OTHER)
        self.assertEqual(self.state(second, first), LOCAL_OWN)

    def test_a_job_that_downloaded_nothing_does_not_take_anothers_file(self):
        first, second = Job(id="a", finished_at=300.0), Job(id="b", finished_at=200.0)
        self.download(second, "PBE0", 2000, stamped=False)
        self.assertEqual(self.state(first, second), LOCAL_OTHER)

    def test_an_input_is_no_ones_download(self):
        # The optimised geometry of one job is the input of the next, which
        # counts it as downloaded without writing it.
        first, second = Job(id="a", finished_at=100.0), Job(id="b", finished_at=200.0)
        self.download(first, "geometry", 1000, stamped=False)
        second.input_files = [self.path]
        second.downloaded_files = [self.path]
        self.assertEqual(self.state(first, second), LOCAL_OWN)
        self.assertEqual(self.state(second, first), LOCAL_OWN)

    def test_jobs_in_one_directory_on_the_host_share_its_files(self):
        # "Work already on the host": the second job fetched the first one's
        # output again along with its own.
        for stamped in (True, False):
            with self.subTest(stamped=stamped):
                first, second = (
                    Job(id=name, host_id="h", remote_dir="/data/prepared", finished_at=ended)
                    for name, ended in (("a", 100.0), ("b", 200.0))
                )
                self.download(first, "same file", 1000, stamped=stamped)
                self.download(second, "same file", 2000, stamped=stamped)
                self.assertEqual(self.state(first, second), LOCAL_OWN)
                self.assertEqual(self.state(second, first), LOCAL_OWN)

    def test_a_malformed_stamp_is_no_stamp(self):
        job = Job(id="a")
        self.download(job, "B3LYP", 1000)
        for bad in ("x", [1], [1, "2"], None):
            with self.subTest(stamp=bad):
                job.download_stamps = {local_key(self.path): bad}
                self.assertEqual(self.state(job), LOCAL_OWN)


if __name__ == "__main__":
    unittest.main()
