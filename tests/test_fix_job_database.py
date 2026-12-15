"""Job databases on network shares and on file systems without hard links."""

from __future__ import annotations

import errno
import os
import shutil
import tempfile
import unittest
from pathlib import Path, PurePosixPath, PureWindowsPath
from unittest.mock import patch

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


def _no_hard_links(source, target):
    raise PermissionError(errno.EPERM, "Operation not permitted")


@unittest.skipIf(os.name == "nt", "Windows installs by rename, not by hard link")
class TestAFileSystemWithoutHardLinks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fix_jobdb_links_")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_a_new_job_database_is_created(self):
        path = os.path.join(self.tmp, "jobs.pmejdb")
        with patch.object(job_database.os, "link", _no_hard_links):
            job_database.write_document(path, {"jobs": []}, exclusive=True)
        self.assertEqual(job_database.read_document(path)["jobs"], [])
        self.assertEqual(
            sorted(os.listdir(self.tmp)), ["jobs.pmejdb"], "the temporary file is left behind"
        )

    def test_an_existing_file_is_still_never_replaced(self):
        source = os.path.join(self.tmp, "new")
        target = os.path.join(self.tmp, "taken")
        Path(source).write_text("new", encoding="utf-8")
        Path(target).write_text("someone else's", encoding="utf-8")
        with patch.object(job_database.os, "link", _no_hard_links):
            with self.assertRaises(FileExistsError):
                job_database.install_new_file(source, target)
        self.assertEqual(Path(target).read_text(encoding="utf-8"), "someone else's")

    def test_another_link_failure_is_not_hidden(self):
        def denied(source, target):
            raise OSError(errno.EIO, "I/O error")

        source = os.path.join(self.tmp, "new")
        Path(source).write_text("new", encoding="utf-8")
        with patch.object(job_database.os, "link", denied):
            with self.assertRaises(OSError):
                job_database.install_new_file(source, os.path.join(self.tmp, "target"))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "target")))


if __name__ == "__main__":
    unittest.main()
