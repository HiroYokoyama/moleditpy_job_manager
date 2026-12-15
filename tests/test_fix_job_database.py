"""Job databases on network shares and on file systems without hard links."""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import PurePosixPath, PureWindowsPath

from job_manager import job_database


class TestTheURIForANetworkShare(unittest.TestCase):
    def test_a_unc_path_has_no_authority(self):
        uri = job_database._sqlite_uri(PureWindowsPath(r"\\myhost\share\jobs.pmejdb"))
        self.assertEqual(uri, "file:////myhost/share/jobs.pmejdb")

    def test_sqlite_reads_the_four_slash_form_as_a_path(self):
        # The old form is refused before any file is touched; the new one is
        # a path SQLite opens (on POSIX "//tmp/x" is "/tmp/x").
        import sqlite3

        tmp = tempfile.mkdtemp(prefix="fix_jobdb_uri_")
        self.addCleanup(shutil.rmtree, tmp, True)
        with self.assertRaises(sqlite3.OperationalError):
            sqlite3.connect("file://myhost/share/jobs.pmejdb?mode=ro", uri=True)
        target = os.path.join(tmp, "jobs.db")
        sqlite3.connect("file:///" + target + "?mode=rwc", uri=True).close()
        self.assertTrue(os.path.exists(target))

    def test_a_drive_path_is_unchanged(self):
        path = PureWindowsPath(r"C:\data\jobs.pmejdb")
        self.assertEqual(job_database._sqlite_uri(path), path.as_uri())

    def test_a_posix_path_is_unchanged(self):
        path = PurePosixPath("/opt/data/jobs.pmejdb")
        self.assertEqual(job_database._sqlite_uri(path), path.as_uri())


if __name__ == "__main__":
    unittest.main()
