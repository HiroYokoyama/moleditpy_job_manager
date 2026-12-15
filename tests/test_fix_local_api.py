"""Local API: client errors and timeouts, stale endpoint files, the GUI bridge,
the port field, and folder scans of malformed records."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest

import pytest

from job_manager import api_client
from job_manager.api_client import JobApiError, JobManagerClient


def dead_pid() -> int:
    """A pid that certainly belonged to a process that has exited."""
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return child.pid


class TestTheClientWrapsEveryTransportFailure(unittest.TestCase):
    def serve_once(self, handle):
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        self.addCleanup(listener.close)

        def run():
            connection, _ = listener.accept()
            with connection:
                handle(connection)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        return f"http://127.0.0.1:{listener.getsockname()[1]}/api/v1"

    def test_a_server_that_never_answers_times_out_as_an_api_error(self):
        done = threading.Event()
        url = self.serve_once(lambda connection: done.wait(5))
        self.addCleanup(done.set)
        client = JobManagerClient(url=url, token="t", timeout=0.3)
        with self.assertRaises(JobApiError):
            client.ping()

    def test_a_connection_dropped_before_the_answer_is_an_api_error(self):
        def drop(connection):
            connection.recv(65536)

        url = self.serve_once(drop)
        client = JobManagerClient(url=url, token="t", timeout=5)
        with self.assertRaises(JobApiError):
            client.ping()

    def test_the_default_timeout_outlasts_the_servers_worst_case(self):
        from job_manager.api_types import DOWNLOAD_TIMEOUT, REMOTE_TIMEOUT

        gui_timeout = 30.0  # api_server.GUI_TIMEOUT, which needs Qt to import
        self.assertGreater(api_client.DEFAULT_TIMEOUT, gui_timeout + REMOTE_TIMEOUT)
        self.assertGreater(api_client.DOWNLOAD_TIMEOUT, gui_timeout + DOWNLOAD_TIMEOUT)


class TestAStaleEndpointFile(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp(prefix="fix_api_")
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(4)
        self.addCleanup(self.listener.close)
        self.port = self.listener.getsockname()[1]

    def publish(self, pid):
        with open(os.path.join(self.directory, "api.json"), "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "port": self.port,
                    "pid": pid,
                    "token": "secret",
                    "url": f"http://127.0.0.1:{self.port}/api/v1",
                },
                handle,
            )

    def test_a_dead_process_is_not_another_instance(self):
        from job_manager import api_core

        self.publish(dead_pid())
        self.assertIsNone(api_core.live_endpoint(self.directory))

    @pytest.mark.skipif(os.name != "posix", reason="the client probes pids on POSIX only")
    def test_the_client_does_not_send_the_token_to_whatever_took_the_port(self):
        self.publish(dead_pid())
        with self.assertRaisesRegex(JobApiError, "not running"):
            api_client.discover(self.directory)

    def test_a_running_process_is_still_found(self):
        from job_manager import api_core

        self.publish(os.getppid())
        self.assertEqual(api_core.live_endpoint(self.directory)["port"], self.port)
        self.assertEqual(api_client.discover(self.directory)["token"], "secret")


class TestFolderScanOfMalformedRecords(unittest.TestCase):
    def test_one_bad_record_does_not_end_the_scan(self):
        from job_manager.folder_scan import scan_folder
        from job_manager.job_metadata import FORMAT, SERVER_FORMAT, SERVER_METADATA_NAME

        root = tempfile.mkdtemp(prefix="fix_scan_")
        bad = os.path.join(root, "bad")
        os.makedirs(bad)
        with open(os.path.join(bad, SERVER_METADATA_NAME), "w", encoding="utf-8") as handle:
            json.dump({"format": SERVER_FORMAT, "job": "not a dict"}, handle)
        with open(os.path.join(bad, "mol.out"), "w", encoding="utf-8") as handle:
            handle.write("x")
        history = os.path.join(root, "history")
        os.makedirs(history)
        from job_manager.job_metadata import METADATA_PREFIX

        record = {
            "format": FORMAT,
            "job": {"id": "j1", "name": "mol"},
            "history": [{"event": "finished", "state": "DONE", "at": "yesterday"}],
        }
        with open(os.path.join(history, f"{METADATA_PREFIX}j1.json"), "w", encoding="utf-8") as h:
            json.dump(record, h)
        good = os.path.join(root, "good")
        os.makedirs(good)
        with open(os.path.join(good, "water.out"), "w", encoding="utf-8") as handle:
            handle.write("x")
        result = scan_folder(root)
        self.assertTrue(any(job.name == "mol" for job in result.jobs))
        self.assertGreaterEqual(len(result.jobs), 2)


class TestTheGuiBridge(unittest.TestCase):
    def test_a_request_already_running_is_not_reported_as_busy(self):
        pytest.importorskip("PySide6.QtWidgets")
        import time

        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QApplication

        from job_manager.api_server import _GuiBridge

        QApplication.instance() or QApplication([])
        bridge = _GuiBridge()
        self.addCleanup(bridge.deleteLater)
        requested = threading.Event()
        bridge._requested.connect(lambda box: requested.set(), Qt.ConnectionType.DirectConnection)
        outcome = []

        def slow():
            time.sleep(1.5)
            return "submitted"

        def request():
            try:
                outcome.append(bridge.call(slow, timeout=1.0))
            except Exception as exc:  # noqa: BLE001 - recorded for the assertion
                outcome.append(exc)

        client = threading.Thread(target=request)
        client.start()
        self.assertTrue(requested.wait(2))
        QApplication.processEvents()
        client.join(5)
        self.assertEqual(outcome, ["submitted"])


class TestThePortField(unittest.TestCase):
    def test_only_a_finished_port_entry_is_applied(self):
        pytest.importorskip("PySide6.QtWidgets")
        from unittest.mock import MagicMock

        from PySide6.QtWidgets import QApplication

        from job_manager.api_dialog import ApiDialog

        QApplication.instance() or QApplication([])
        service = MagicMock()
        service.store.get_pref.side_effect = lambda key, default=None: default
        dialog = ApiDialog(service)
        self.addCleanup(dialog.deleteLater)
        self.assertFalse(dialog.spin_port.keyboardTracking())
