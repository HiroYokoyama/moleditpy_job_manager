"""Publishing the web view to a tailnet, without disturbing what else is published there."""

from __future__ import annotations

import json
import unittest
import unittest.mock

import pytest

pytest.importorskip("PySide6.QtWidgets", reason="PySide6 is not installed")

from job_manager import web_monitor  # noqa: E402

from .test_host_monitor_gui import HostMonitorTestCase  # noqa: E402


class FakeTailscale:
    """Records every call and answers ``status --json`` with real UTF-8 bytes."""

    def __init__(self, serve_status=None):
        self.calls = []
        self.serve_status = serve_status or {}

    def run(self, args, **kwargs):
        self.calls.append((args, kwargs))
        if args[1:3] == ["status", "--json"]:
            raw = json.dumps(
                {
                    "BackendState": "Running",
                    "CertDomains": ["mybox.tail1234.ts.net"],
                    "Self": {"DNSName": "mybox.tail1234.ts.net.", "HostName": "計算機"},
                },
                ensure_ascii=False,
            ).encode("utf-8")
            stdout = raw.decode(kwargs.get("encoding") or "cp932")
        elif args[1:4] == ["serve", "status", "--json"]:
            stdout = json.dumps(self.serve_status)
        else:
            stdout = ""

        class Done:
            returncode, stderr = 0, ""

        done = Done()
        done.stdout = stdout
        return done

    def __enter__(self):
        self._patches = [
            unittest.mock.patch.object(web_monitor.shutil, "which", return_value="/ts"),
            unittest.mock.patch.object(web_monitor.subprocess, "run", self.run),
        ]
        for patcher in self._patches:
            patcher.start()
        return self

    def __exit__(self, *exc):
        for patcher in self._patches:
            patcher.stop()


class TestOnlyItsOwnPortIsTouched(unittest.TestCase):
    def test_serve_uses_its_own_https_port_not_the_default(self):
        with FakeTailscale() as fake:
            ok, _ = web_monitor.serve_on_tailnet(8770)
        self.assertTrue(ok)
        serve = [args for args, _ in fake.calls if args[1] == "serve"]
        self.assertEqual(serve, [["/ts", "serve", "--bg", "--https=8770", "8770"]])

    def test_unpublish_never_resets_everything(self):
        with FakeTailscale() as fake:
            web_monitor.stop_serving_on_tailnet(8770)
        self.assertNotIn("reset", fake.calls[0][0])
        self.assertEqual(fake.calls[0][0][1:], ["serve", "--https=8770", "off"])

    def test_the_link_names_the_port(self):
        server = web_monitor.WebMonitorServer()
        self.addCleanup(server.stop)
        port = server.start(0)
        self.assertTrue(
            server.tailscale_url("mybox.ts.net").startswith(f"https://mybox.ts.net:{port}/")
        )

    def test_whether_a_port_is_served_is_read_from_tailscale(self):
        with FakeTailscale({"TCP": {"443": {"HTTPS": True}, "8770": {"HTTPS": True}}}):
            self.assertTrue(web_monitor.served_on_tailnet(8770))
            self.assertFalse(web_monitor.served_on_tailnet(8771))
        with FakeTailscale({}):
            self.assertFalse(web_monitor.served_on_tailnet(8770))


class TestTheCLIOutputIsUTF8(unittest.TestCase):
    def test_a_non_ascii_display_name_does_not_break_reading_status(self):
        # The fake decodes with whatever encoding it is asked for, as Windows
        # does with the locale's cp932 when none is given.
        with FakeTailscale():
            self.assertEqual(web_monitor.tailscale_dns_name(), "mybox.tail1234.ts.net")
            self.assertEqual(web_monitor.tailnet_https_ready(), (True, ""))


class TestUnpublishAfterReopening(HostMonitorTestCase):
    def setUp(self):
        super().setUp()
        for name, value in (
            ("tailscale_available", lambda: True),
            ("tailscale_dns_name", lambda: "mybox.tail1234.ts.net"),
        ):
            patcher = unittest.mock.patch(f"job_manager.web_monitor_dialog.{name}", value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def dialog(self, served):
        from job_manager.web_monitor_dialog import WebMonitorDialog

        with unittest.mock.patch(
            "job_manager.web_monitor_dialog.served_on_tailnet", lambda port: served
        ):
            window = WebMonitorDialog(self.web(), parent=None)
        self.addCleanup(window.deleteLater)
        return window

    def test_a_publish_from_an_earlier_window_can_be_withdrawn(self):
        self.web().start()
        self.assertTrue(self.dialog(served=True).btn_unserve.isEnabled())

    def test_it_can_be_withdrawn_after_the_server_stopped(self):
        self.web().start()
        port = self.web().port
        self.web().stop()
        window = self.dialog(served=True)
        self.assertTrue(window.btn_unserve.isEnabled())
        seen = {}

        def stop(p):
            seen["port"] = p
            return True, ""

        with unittest.mock.patch("job_manager.web_monitor_dialog.stop_serving_on_tailnet", stop):
            window.btn_unserve.click()
        self.assertEqual(seen["port"], port)
        self.assertFalse(window.btn_unserve.isEnabled())

    def test_nothing_published_offers_nothing_to_withdraw(self):
        self.web().start()
        self.assertFalse(self.dialog(served=False).btn_unserve.isEnabled())


if __name__ == "__main__":
    unittest.main()
