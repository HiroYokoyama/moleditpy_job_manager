"""Server downloads onto a file system without hard links."""

import errno
import os
import uuid
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

import pytest

pytest.importorskip("cryptography")

from job_manager import job_database  # noqa: E402
from job_manager.server_files import download_paths  # noqa: E402

JOB = str(uuid.UUID(int=1))


class Client:
    def request(self, method, route):
        path = parse_qs(urlsplit(route).query, keep_blank_values=True)["path"][0]
        if route.startswith("/browse/stat?"):
            return {"exists": True, "type": "directory" if path == JOB else "file"}
        return {
            "entries": [
                {"name": name, "path": f"{JOB}/{name}", "type": "file"}
                for name in ("a.out", "b.out")
            ],
            "next_offset": None,
        }

    def download(self, identifier, relative, target):
        Path(target).write_bytes(relative.encode())
        return Path(target)


@pytest.mark.skipif(os.name == "nt", reason="Windows installs by rename, not by hard link")
def test_every_file_arrives_without_hard_links(tmp_path):
    def no_links(source, target):
        raise PermissionError(errno.EPERM, "Operation not permitted")

    with patch.object(job_database.os, "link", no_links):
        downloaded, skipped = download_paths(Client(), [JOB], tmp_path)
    assert skipped == []
    assert sorted(Path(p).name for p in downloaded) == ["a.out", "b.out"]
    assert (tmp_path / JOB / "a.out").read_bytes() == b"a.out"


def test_a_file_that_cannot_be_written_is_skipped_not_fatal(tmp_path):
    def broken(source, target):
        raise OSError(errno.EIO, "I/O error")

    with patch("job_manager.server_files.install_new_file", broken):
        downloaded, skipped = download_paths(Client(), [JOB], tmp_path)
    assert downloaded == []
    assert len(skipped) == 2
