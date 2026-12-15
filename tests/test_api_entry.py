"""The plugin's side of the API: the switch, the lifetime, and `submit_job()`.

The security posture is a property of *this* file's behaviour, not only of the
server's: a plugin that starts listening because it was installed would be a
different plugin, so "off unless the preference says otherwise" is asserted
here against the real entry point.
"""

import importlib
import os
import json
import shutil
import socket
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("PySide6.QtWidgets", reason="PySide6 is not installed")

import job_manager  # noqa: E402
from job_manager.api_core import ApiError  # noqa: E402
from job_manager.models import HostProfile, Job  # noqa: E402
from job_manager.store import JobStore  # noqa: E402


class ApiEntryTestCase(unittest.TestCase):
    """A private data directory: the plugin reads one at load."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="api_entry_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self._previous_dir = os.environ.get("MOLEDITPY_JOB_MANAGER_DIR")
        os.environ["MOLEDITPY_JOB_MANAGER_DIR"] = self.tmp
        self.addCleanup(self._restore)
        importlib.reload(job_manager)
        self.addCleanup(job_manager.shutdown)
        self.context = MagicMock()
        self.context.get_window.return_value = None

    def _restore(self):
        if self._previous_dir is None:
            os.environ.pop("MOLEDITPY_JOB_MANAGER_DIR", None)
        else:
            os.environ["MOLEDITPY_JOB_MANAGER_DIR"] = self._previous_dir
        job_manager._context = None
        job_manager._service = None
        job_manager._status_widget = None
        job_manager._api_server = None
        job_manager._api_watch = None

    def enable_api(self):
        store = JobStore(self.tmp)
        store.set_pref("api_enabled", True)
        store.set_pref("api_port", 0)

    def make_host(self):
        service = job_manager.get_service()
        return service.store.add_host(HostProfile(name="mycluster", scheduler="slurm"))


class TestTheSwitch(ApiEntryTestCase):
    def test_loading_the_plugin_starts_nothing(self):
        # The whole security posture: a machine where this is merely installed
        # has no socket open and no token on disk.
        job_manager.initialize(self.context)
        self.assertFalse(job_manager.api_is_running())
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "api.json")))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "api_token")))

    def test_the_preference_being_on_starts_it_at_load(self):
        self.enable_api()
        job_manager.initialize(self.context)
        self.assertTrue(job_manager.api_is_running())
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "api.json")))

    def test_an_unreadable_job_list_does_not_start_the_api_or_raise(self):
        with open(os.path.join(self.tmp, "jobs.pmejbs"), "w", encoding="utf-8") as handle:
            handle.write("{ not json")
        job_manager.initialize(self.context)
        self.assertFalse(job_manager.api_is_running())

    def test_start_and_stop_are_idempotent(self):
        job_manager.initialize(self.context)
        port = job_manager.start_api(0)
        self.assertTrue(port)
        self.assertEqual(job_manager.start_api(0), port)
        job_manager.stop_api()
        job_manager.stop_api()
        self.assertFalse(job_manager.api_is_running())

    def test_stopping_without_ever_starting_is_harmless(self):
        job_manager.stop_api()
        self.assertFalse(job_manager.api_is_running())

    def test_a_port_that_cannot_be_bound_is_reported_not_raised(self):
        job_manager.initialize(self.context)
        with patch("job_manager.api_server.JobApiServer.start", side_effect=OSError("no")):
            self.assertEqual(job_manager.start_api(0), 0)
        self.context.show_status_message.assert_called()

    def test_shutdown_closes_the_socket_and_removes_the_endpoint_file(self):
        # A listening socket that outlives the plugin would answer requests
        # with a service that has been torn down underneath it.
        self.enable_api()
        job_manager.initialize(self.context)
        self.assertTrue(job_manager.api_is_running())
        job_manager.shutdown()
        self.assertFalse(job_manager.api_is_running())
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "api.json")))

    def test_the_startup_peek_reads_the_store_once_with_the_api_on(self):
        # Both resume paths take the same store; two would parse both files
        # twice at every launch and leave two views of the same jobs.
        self.enable_api()
        with patch("job_manager.store.JobStore.load", autospec=True) as load:
            job_manager.initialize(self.context)
        self.assertEqual(load.call_count, 1)


class TestAnotherInstanceAlreadyServes(ApiEntryTestCase):
    """Two MoleditPy windows share one state directory and so one endpoint file."""

    def serve_as_other_instance(self):
        listener = socket.socket()
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        with open(os.path.join(self.tmp, "api.json"), "w", encoding="utf-8") as handle:
            json.dump({"port": port, "pid": os.getppid(), "token": "theirs"}, handle)
        return port

    def test_start_defers_and_leaves_their_endpoint_file_alone(self):
        job_manager.initialize(self.context)
        port = self.serve_as_other_instance()
        self.assertEqual(job_manager.start_api(0), port)
        self.assertFalse(job_manager.api_is_running())
        self.assertEqual(job_manager.api_external_port(), port)
        with open(os.path.join(self.tmp, "api.json"), encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["token"], "theirs")

    def test_the_preference_at_load_does_not_start_a_second_server(self):
        self.enable_api()
        port = self.serve_as_other_instance()
        job_manager.initialize(self.context)
        self.assertFalse(job_manager.api_is_running())
        self.assertEqual(job_manager.api_external_port(), port)

    def test_stopping_never_removes_the_other_instance_endpoint_file(self):
        job_manager.initialize(self.context)
        self.serve_as_other_instance()
        job_manager.start_api(0)
        job_manager.stop_api()
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "api.json")))
        self.assertEqual(job_manager.api_external_port(), 0)

    def defer_at_load(self):
        self.enable_api()
        listener = socket.socket()
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        # Nothing accepts, so every liveness probe stays in the backlog. Windows
        # refuses a connection once the backlog is full, which would read as
        # the other instance having gone.
        listener.listen(16)
        port = listener.getsockname()[1]
        with open(os.path.join(self.tmp, "api.json"), "w", encoding="utf-8") as handle:
            json.dump({"port": port, "pid": os.getppid(), "token": "theirs"}, handle)
        job_manager.initialize(self.context)
        self.assertEqual(job_manager.api_external_port(), port)
        return listener

    def test_it_takes_over_when_the_other_instance_stops_serving(self):
        # Closing the MoleditPy that served the API removed api.json and left a
        # second one with the API switched on but nothing listening.
        listener = self.defer_at_load()
        self.assertTrue(job_manager._api_watch.isActive())
        listener.close()
        os.remove(os.path.join(self.tmp, "api.json"))
        job_manager._check_external_api()
        self.assertTrue(job_manager.api_is_running())
        self.assertEqual(job_manager.api_external_port(), 0)
        self.assertFalse(job_manager._api_watch.isActive())
        with open(os.path.join(self.tmp, "api.json"), encoding="utf-8") as handle:
            data = json.load(handle)
        self.assertEqual(data["pid"], os.getpid())
        self.assertEqual(data["port"], job_manager.get_api_server().port)

    def test_it_keeps_deferring_while_the_other_instance_still_serves(self):
        self.defer_at_load()
        job_manager._check_external_api()
        self.assertFalse(job_manager.api_is_running())
        self.assertTrue(job_manager._api_watch.isActive())

    def test_it_does_not_take_over_once_the_api_is_switched_off(self):
        listener = self.defer_at_load()
        job_manager.get_service().store.set_pref("api_enabled", False)
        listener.close()
        os.remove(os.path.join(self.tmp, "api.json"))
        job_manager._check_external_api()
        self.assertFalse(job_manager.api_is_running())
        self.assertFalse(job_manager._api_watch.isActive())

    def test_stopping_the_api_stops_watching_the_other_instance(self):
        self.defer_at_load()
        job_manager.stop_api()
        self.assertFalse(job_manager._api_watch.isActive())

    def test_a_stale_endpoint_file_does_not_stop_a_fresh_start(self):
        job_manager.initialize(self.context)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            dead_port = probe.getsockname()[1]
        with open(os.path.join(self.tmp, "api.json"), "w", encoding="utf-8") as handle:
            json.dump({"port": dead_port, "pid": os.getpid() + 1}, handle)
        port = job_manager.start_api(0)
        self.assertTrue(port)
        self.assertTrue(job_manager.api_is_running())
        self.assertEqual(job_manager.api_external_port(), 0)


class TestHostStyleReload(ApiEntryTestCase):
    """The host reloads by re-executing the package as a new module object.

    It calls no teardown hook, so the old load's server would keep its port
    and its ``api.json`` unless the new load retires it.
    """

    def load_copy(self, name):
        package_dir = os.path.dirname(job_manager.__file__)
        spec = importlib.util.spec_from_file_location(
            name,
            os.path.join(package_dir, "__init__.py"),
            submodule_search_locations=[package_dir],
        )
        module = importlib.util.module_from_spec(spec)
        import sys

        sys.modules[name] = module
        self.addCleanup(self._drop_copy, name)
        spec.loader.exec_module(module)
        return module

    @staticmethod
    def _drop_copy(name):
        import sys

        module = sys.modules.get(name)
        if module is not None:
            module.shutdown()
        for key in [k for k in sys.modules if k == name or k.startswith(name + ".")]:
            del sys.modules[key]

    def make_context(self):
        registry = {}
        context = MagicMock()
        context.register_window.side_effect = registry.__setitem__
        context.get_window.side_effect = registry.get
        return context

    def test_the_new_load_replaces_the_old_load_api(self):
        self.enable_api()
        context = self.make_context()
        first = self.load_copy("jm_reload_a")
        first.initialize(context)
        self.assertTrue(first.api_is_running())
        old_port = first.get_api_server().port

        second = self.load_copy("jm_reload_b")
        second.initialize(context)

        self.assertFalse(first.api_is_running())
        self.assertTrue(second.api_is_running())
        # The old socket is closed and the endpoint file is the new server's.
        with open(os.path.join(self.tmp, "api.json"), encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["port"], second.get_api_server().port)
        with socket.socket() as probe:
            probe.settimeout(0.5)
            if old_port != second.get_api_server().port:
                self.assertNotEqual(probe.connect_ex(("127.0.0.1", old_port)), 0)
        self.assertEqual(second.api_external_port(), 0)

    def test_a_reload_with_the_api_off_starts_nothing(self):
        context = self.make_context()
        self.load_copy("jm_reload_c").initialize(context)
        second = self.load_copy("jm_reload_d")
        second.initialize(context)
        self.assertFalse(second.api_is_running())
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "api.json")))

    def test_a_previous_teardown_that_raises_does_not_block_the_load(self):
        context = self.make_context()
        context.register_window(job_manager.API_TEARDOWN_KEY, MagicMock(side_effect=OSError("x")))
        context.register_window(
            job_manager.LOAD_TEARDOWN_KEY, MagicMock(side_effect=RuntimeError("x"))
        )
        job_manager.initialize(context)  # must not raise

    def test_the_new_load_retires_the_old_loads_tray(self):
        # Otherwise every reload leaves one more tray icon behind.
        context = self.make_context()
        first = self.load_copy("jm_reload_tray_a")
        first.initialize(context)
        first.get_service()
        old_presence = sys.modules["jm_reload_tray_a.presence"]
        self.assertIsNotNone(old_presence.current())

        second = self.load_copy("jm_reload_tray_b")
        second.initialize(context)

        self.assertIsNone(old_presence.current())

    def test_reloading_the_same_package_name_removes_the_old_tray(self):
        name = "jm_reload_same_name"
        context = self.make_context()
        first = self.load_copy(name)
        self.addCleanup(first.shutdown)
        first.initialize(context)
        notify = importlib.import_module(name + ".notify")
        with patch.object(notify, "available", return_value=True):
            first.get_service()
        old_presence = sys.modules[name + ".presence"]
        old_tray = notify._tray
        self.assertTrue(old_tray.isVisible())

        # The host purges the package and its submodules before re-executing
        # under the same name; different aliases do not reproduce this bug.
        for key in [k for k in sys.modules if k == name or k.startswith(name + ".")]:
            del sys.modules[key]
        second = self.load_copy(name)
        second.initialize(context)
        new_notify = importlib.import_module(name + ".notify")
        with patch.object(new_notify, "available", return_value=True):
            service = second.get_service()
            second.initialize(context)

        self.assertIsNone(old_presence.current())
        self.assertIsNone(notify._tray)
        self.assertFalse(old_tray.isVisible())
        self.assertIsNone(old_tray.contextMenu())
        self.assertIsNot(new_notify._tray, old_tray)
        self.assertTrue(new_notify._tray.isVisible())
        self.assertIs(second.get_service(), service)

    def test_the_old_loads_service_stops_polling(self):
        # Two pollers querying every host, and every job ending announced twice.
        context = self.make_context()
        first = self.load_copy("jm_reload_svc_a")
        first.initialize(context)
        old_service = first.get_service()

        with patch.object(
            old_service.poller, "shutdown", wraps=old_service.poller.shutdown
        ) as stopped:
            second = self.load_copy("jm_reload_svc_b")
            second.initialize(context)

        stopped.assert_called_once()
        self.assertIsNone(first._service)

    def test_a_job_ending_after_a_reload_is_announced_once(self):
        context = self.make_context()
        first = self.load_copy("jm_reload_once_a")
        first.initialize(context)
        old_service = first.get_service()
        second = self.load_copy("jm_reload_once_b")
        second.initialize(context)
        new_service = second.get_service()
        job = Job(name="opt", host_name="myhost", host_id="h1", scheduler="slurm")
        for service in (old_service, new_service):
            service.store.jobs[job.id] = job

        with (
            patch.object(sys.modules["jm_reload_once_a.notify"], "notify") as old_notify,
            patch.object(sys.modules["jm_reload_once_b.notify"], "notify") as new_notify,
        ):
            new_service.job_finished.emit(job.id, "DONE")
            # The old service is shut down; nothing of the old load answers.
            first._notify_finished(job.id, "DONE")

        new_notify.assert_called_once()
        old_notify.assert_not_called()

    def test_the_old_loads_status_bar_counter_is_removed(self):
        from PySide6.QtWidgets import QMainWindow

        main = QMainWindow()
        self.addCleanup(main.deleteLater)
        context = self.make_context()
        context.get_main_window.return_value = main
        first = self.load_copy("jm_reload_bar_a")
        first.initialize(context)
        first.get_service()
        old_widget = first._status_widget
        self.assertIsNotNone(old_widget)

        second = self.load_copy("jm_reload_bar_b")
        second.initialize(context)
        second.get_service()

        self.assertIsNone(first._status_widget)
        self.assertIsNone(old_widget.parent())
        counters = [w for w in main.statusBar().children() if type(w).__name__ == "JobStatusWidget"]
        self.assertEqual(len(counters), 1)

    def test_the_old_loads_windows_are_closed_and_forgotten(self):
        # They hold the old service; left open they would show a list that
        # never updates, and the next "open" would raise the dead one.
        context = self.make_context()
        first = self.load_copy("jm_reload_win_a")
        first.initialize(context)
        monitor, hosts = MagicMock(), MagicMock()
        context.register_window(first.WINDOW_KEY, monitor)
        context.register_window(first.HOST_MONITOR_WINDOW_KEY, hosts)

        self.load_copy("jm_reload_win_b").initialize(context)

        monitor.close.assert_called_once()
        hosts.close.assert_called_once()
        self.assertIsNone(context.get_window(first.WINDOW_KEY))
        self.assertIsNone(context.get_window(first.HOST_MONITOR_WINDOW_KEY))

    def test_a_load_from_before_2_0_is_shut_down_through_its_stop_api(self):
        # 1.8.x registered only stop_api. Its globals are its module's, which
        # is where that load's shutdown lives.
        context = self.make_context()
        first = self.load_copy("jm_reload_old_a")
        first.initialize(context)
        old_service = first.get_service()
        context.register_window(first.LOAD_TEARDOWN_KEY, None)

        with patch.object(
            old_service.poller, "shutdown", wraps=old_service.poller.shutdown
        ) as stopped:
            self.load_copy("jm_reload_old_b").initialize(context)

        stopped.assert_called_once()
        self.assertIsNone(first._service)

    def _tray_of(self, module):
        presence = module._runtime_modules.get("presence")
        current = presence.current() if presence is not None else None
        return getattr(current, "tray", None)

    def test_a_reload_keeps_a_taken_over_job_manager_counted_as_opened(self):
        # Updating the plugin reloads it after this session took the Job
        # Manager over from a tray process. The new load finds no tray process
        # left, and used to start unopened: closing MoleditPy then ended the
        # Job Manager instead of handing it back.
        context = self.make_context()
        first = self.load_copy("jm_reload_taken_a")
        with patch.object(first, "_take_tracking_back", return_value=(True, False)):
            first.initialize(context)
        self.assertTrue(self._tray_of(first).opened)

        second = self.load_copy("jm_reload_taken_b")
        with patch.object(second, "_take_tracking_back", return_value=(False, False)):
            second.initialize(context)
        self.assertIsNotNone(second.get_service(create=False))
        self.assertTrue(self._tray_of(second).opened)

    def test_a_reload_of_an_unopened_load_stays_unopened(self):
        context = self.make_context()
        first = self.load_copy("jm_reload_unopened_a")
        with patch.object(first, "_take_tracking_back", return_value=(False, False)):
            first.initialize(context)

        second = self.load_copy("jm_reload_unopened_b")
        with patch.object(second, "_take_tracking_back", return_value=(False, False)):
            second.initialize(context)
        self.assertIsNone(second.get_service(create=False))

    def test_initialising_the_same_module_twice_is_not_a_reload(self):
        context = self.make_context()
        job_manager.initialize(context)
        service = job_manager.get_service()
        job_manager.initialize(context)
        self.assertIs(job_manager._service, service)

    def test_a_reload_still_defers_to_a_different_live_instance(self):
        context = self.make_context()
        first = self.load_copy("jm_reload_e")
        first.initialize(context)
        with socket.socket() as other:
            other.bind(("127.0.0.1", 0))
            other.listen(1)
            port = other.getsockname()[1]
            with open(os.path.join(self.tmp, "api.json"), "w", encoding="utf-8") as handle:
                json.dump({"port": port, "pid": os.getppid()}, handle)
            second = self.load_copy("jm_reload_f")
            second.initialize(context)
            self.assertEqual(second.start_api(0), port)
            self.assertFalse(second.api_is_running())


class TestSubmitJob(ApiEntryTestCase):
    """The in-process handoff, for a plugin that would otherwise use a socket."""

    def setUp(self):
        super().setUp()
        job_manager.initialize(self.context)
        self.host = self.make_host()
        handle, self.input_path = tempfile.mkstemp(suffix=".inp", dir=self.tmp)
        os.close(handle)

    def test_it_submits_without_opening_the_wizard(self):
        self.context.get_window.reset_mock()  # initialize() looks up its own teardown
        with patch.object(job_manager.get_service(), "submit") as submit:
            submit.return_value = Job(name="water", host_id=self.host.id, host_name=self.host.name)
            record = job_manager.submit_job(
                {
                    "host": "mycluster",
                    "files": [self.input_path],
                    "command": "mycommand {input}",
                    "name": "water",
                }
            )
        self.assertEqual(record["name"], "water")
        self.context.get_window.assert_not_called()

    def test_a_bad_request_raises_an_ApiError_with_a_readable_message(self):
        with self.assertRaises(ApiError) as caught:
            job_manager.submit_job({"host": "nowhere", "command": "x"})
        self.assertEqual(caught.exception.status, 404)
        self.assertIn("mycluster", caught.exception.message)

    def test_it_is_the_same_handler_the_socket_serves(self):
        # Not a parallel implementation: the same JobApi.submit, so a rule
        # added for one caller cannot be missing for the other.
        with patch("job_manager.api_core.JobApi.submit") as submit:
            submit.return_value = {"job": {"id": "x"}}
            self.assertEqual(job_manager.submit_job({"host": "mycluster"}), {"id": "x"})
        submit.assert_called_once_with({"host": "mycluster"})


class TestTheApiDialog(ApiEntryTestCase):
    def setUp(self):
        super().setUp()
        job_manager.initialize(self.context)
        from job_manager.api_dialog import ApiDialog

        self.dialog = ApiDialog(job_manager.get_service())
        self.addCleanup(self.dialog.deleteLater)

    def test_it_opens_showing_the_api_as_off(self):
        self.assertFalse(self.dialog.chk_enabled.isChecked())
        self.assertEqual(self.dialog.txt_url.text(), "")
        self.assertIn("Not listening", self.dialog.lbl_status.text())

    def test_ticking_it_starts_the_server_and_remembers_the_choice(self):
        self.dialog.chk_enabled.setChecked(True)
        self.assertTrue(job_manager.api_is_running())
        self.assertTrue(job_manager.get_service().store.get_pref("api_enabled"))
        self.assertTrue(self.dialog.txt_url.text().startswith("http://127.0.0.1:"))
        self.assertTrue(self.dialog.txt_token.text())

    def test_unticking_it_stops_the_server_and_remembers_that_too(self):
        self.dialog.chk_enabled.setChecked(True)
        self.dialog.chk_enabled.setChecked(False)
        self.assertFalse(job_manager.api_is_running())
        self.assertFalse(job_manager.get_service().store.get_pref("api_enabled"))

    def test_the_token_is_masked_until_it_is_asked_for(self):
        from PySide6.QtWidgets import QLineEdit

        self.assertEqual(self.dialog.txt_token.echoMode(), QLineEdit.EchoMode.Password)

    def test_changing_the_port_while_it_runs_rebinds_it(self):
        self.dialog.chk_enabled.setChecked(True)
        first = job_manager.get_api_server().port
        self.dialog.spin_port.setValue(first + 1 if first < 65535 else first - 1)
        self.assertTrue(job_manager.api_is_running())
        self.assertNotEqual(job_manager.get_api_server().port, first)

    def test_the_new_token_button_replaces_the_token_after_confirmation(self):
        from PySide6.QtWidgets import QMessageBox

        self.dialog.chk_enabled.setChecked(True)
        before = self.dialog.txt_token.text()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            self.dialog._renew()
        self.assertNotEqual(self.dialog.txt_token.text(), before)

    def test_declining_the_confirmation_keeps_the_token(self):
        from PySide6.QtWidgets import QMessageBox

        self.dialog.chk_enabled.setChecked(True)
        before = self.dialog.txt_token.text()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No):
            self.dialog._renew()
        self.assertEqual(self.dialog.txt_token.text(), before)


if __name__ == "__main__":
    unittest.main()
