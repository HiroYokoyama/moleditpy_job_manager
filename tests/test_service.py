"""JobService: submit, state transitions, auto-download, cancel, teardown."""

import os
import shutil
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("PySide6.QtCore", reason="PySide6 is not installed")

from job_manager.models import (  # noqa: E402
    SENTINEL_NAME,
    Job,
    STATE_CANCELLED,
    STATE_DONE,
    STATE_FAILED,
    STATE_RUNNING,
    STATE_SUBMITTED,
    STATE_UPLOADING,
)
from job_manager.service import JobService  # noqa: E402
from job_manager.store import JobStore  # noqa: E402

from .fakes import FakeTransport, make_host, make_preset  # noqa: E402
from .test_poller import SyncPool  # noqa: E402


class ServiceTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="service_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.store = JobStore(self.tmp)
        self.store.set_pref("download_root", os.path.join(self.tmp, "downloads"))
        self.host = make_host()
        self.store.add_host(self.host)
        self.service = JobService(self.store)
        self.service.pool = SyncPool()
        self.service.poller.pool = SyncPool()
        self.transport = FakeTransport(self.host).when("sbatch", stdout="4242\n")
        self.service.transport_for = lambda host: self.transport
        self.addCleanup(self.service.shutdown)

        self.input_path = os.path.join(self.tmp, "mol.inp")
        with open(self.input_path, "w", encoding="utf-8") as handle:
            handle.write("! B3LYP\n")

    def submit(self, **kwargs):
        preset = kwargs.pop("preset", make_preset())
        return self.service.submit(self.host, preset, "mol", [self.input_path], **kwargs)


class TestSubmittingWorkAlreadyOnTheHost(ServiceTestCase):
    """The service's half of a command-only job; the rest is in
    tests/test_command_only.py."""

    def setUp(self):
        super().setUp()
        self.transport.when("PRESENT", stdout="PRESENT\n")

    def submit_there(self, **kwargs):
        defaults = dict(remote_dir="~/runs/mol42", remote_input="mol.inp")
        defaults.update(kwargs)
        return self.service.submit(self.host, make_preset(), "", [], **defaults)

    def test_the_directory_is_recorded_as_the_users_own(self):
        job = self.submit_there()
        self.assertEqual(job.remote_dir, "~/runs/mol42")
        self.assertTrue(job.remote_dir_provided)

    def test_an_unnamed_job_is_named_after_what_it_is_about(self):
        self.assertEqual(self.submit_there().name, "mol.inp")
        self.assertEqual(self.submit_there(remote_input="").name, "mol42")

    def test_the_stored_job_keeps_the_names_the_wrapper_was_written_with(self):
        # The poller reads the sentinel by name; a stored job left on the
        # shared default would look LOST for ever.
        job = self.submit_there()
        stored = self.store.jobs[job.id]
        self.assertTrue(stored.sentinel_name.endswith(stored.id))
        self.assertIn(stored.id, stored.script_name)

    def test_results_go_to_the_download_folder(self):
        # There is no local input for them to sit beside.
        job = self.submit_there()
        self.assertTrue(job.local_dir.startswith(self.store.download_root()))

    def test_a_missing_directory_fails_the_job_rather_than_creating_it(self):
        self.transport.clear_rules()
        self.transport.when("sbatch", stdout="4242\n")
        job = self.submit_there()
        self.assertEqual(job.state, STATE_FAILED)
        self.assertIn("~/runs/mol42", job.last_error)
        self.assertFalse(self.transport.ran("mkdir -p ~/runs/mol42"))

    def test_listing_a_remote_directory(self):
        seen = []
        self.transport.when("ls -p", stdout="a.out\nb.out\nsub/\n")
        self.service.list_remote_dir(self.host, "~/runs/mol42", seen.append)
        self.assertEqual(seen, [["a.out", "b.out"]])

    def test_listing_a_directory_that_is_not_there_reports_it(self):
        self.transport.clear_rules()
        failures = []
        self.service.list_remote_dir(self.host, "~/nope", lambda names: None, failures.append)
        self.assertTrue(failures)
        self.assertIn("~/nope", failures[0])


class TestSubmit(ServiceTestCase):
    def test_job_is_recorded_immediately(self):
        job = self.submit()
        self.assertIn(job.id, self.service.store.jobs)

    def test_state_reaches_submitted(self):
        job = self.submit()
        self.assertEqual(job.state, STATE_SUBMITTED)
        self.assertEqual(job.remote_job_id, "4242")

    def test_the_job_survives_a_restart(self):
        job = self.submit()
        self.assertEqual(JobStore(self.tmp).jobs[job.id].remote_job_id, "4242")

    def test_results_land_beside_the_input_by_default(self):
        # Where the user is already working, rather than a central store they
        # then have to go hunting through.
        job = self.submit()
        self.assertEqual(job.local_dir, os.path.dirname(os.path.abspath(job.input_files[0])))

    def test_local_dir_is_under_the_download_root_when_that_is_asked_for(self):
        self.store.set_pref("download_beside_input", False)
        job = self.submit()
        self.assertTrue(job.local_dir.startswith(self.store.download_root()))

    def test_transport_is_closed_after_submitting(self):
        self.submit()
        self.assertGreaterEqual(self.transport.closed, 1)

    def test_no_connection_is_opened_while_waiting_for_a_predecessor(self):
        # Resolving a chained job's predecessor polls an in-memory object for
        # up to two minutes and needs no connection. Opening the transport
        # first held an idle ssh -- and a ControlMaster process with it -- for
        # the whole wait.
        order = []
        predecessor = Job(name="first", host_id=self.host.id, state=STATE_RUNNING)
        predecessor.remote_job_id = "1111"
        self.store.jobs[predecessor.id] = predecessor

        with patch.object(
            self.service, "_chain_pid", side_effect=lambda *a, **k: order.append("waited") or ""
        ):
            with patch.object(
                self.service,
                "transport_for",
                side_effect=lambda *a, **k: order.append("connected") or self.transport,
            ):
                self.submit(after_job=predecessor)

        self.assertEqual(order[:2], ["waited", "connected"])

    def test_polling_starts_after_a_submit(self):
        self.submit()
        self.assertTrue(self.service.poller.timer.isActive())

    def test_failure_marks_the_job_failed_and_reports(self):
        self.transport.clear_rules()
        self.transport.when("sbatch", rc=1, stderr="Invalid account")
        errors = []
        self.service.error.connect(errors.append)
        job = self.submit()
        self.assertEqual(job.state, STATE_FAILED)
        self.assertIn("Invalid account", job.last_error)
        self.assertTrue(errors)

    def test_uploading_state_is_visible_before_completion(self):
        # Nothing runs inline in the real pool, so the record starts UPLOADING.
        held = []
        self.addCleanup(setattr, self.service, "pool", self.service.pool)
        self.service.pool = MagicMock(_job_manager_stopping=False)
        self.service.pool.start.side_effect = held.append
        job = self.submit()

        self.assertEqual(job.state, STATE_UPLOADING)
        self.assertEqual(self.store.jobs[job.id].state, STATE_UPLOADING)
        self.assertEqual(self.transport.commands, [])

        [task] = held
        task.run_sync()
        self.assertEqual(self.store.jobs[job.id].state, STATE_SUBMITTED)

    def test_preset_auto_download_flag_is_honoured(self):
        job = self.submit(preset=make_preset(auto_download=False))
        self.assertFalse(job.auto_download)

    def test_explicit_override_beats_the_preset(self):
        job = self.submit(preset=make_preset(auto_download=False), auto_download=True)
        self.assertTrue(job.auto_download)


class TestRoundTrip(ServiceTestCase):
    def test_individual_downloads_preserve_previous_files_and_emit_only_new_paths(self):
        job = self.submit()
        job.touch(STATE_DONE)
        first = os.path.join(self.tmp, "first.out")
        second = os.path.join(self.tmp, "second.out")
        for path in (first, second):
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("complete\n")
        job.downloaded_files = [first, os.path.join(self.tmp, "deleted.out")]
        ready = []
        self.service.results_ready.connect(lambda _, paths: ready.append(paths))
        with patch("job_manager.service.fetch_results", return_value=[second]):
            self.service.download(job, names=["second.out"])
        self.assertEqual(job.downloaded_files, [first, second])
        self.assertEqual(ready, [[second]])
        with patch("job_manager.service.fetch_results", return_value=[]):
            self.service.download(job, names=["missing.out"])
        self.assertTrue(job.downloaded)
        self.assertEqual(job.downloaded_files, [first, second])

    def test_download_resumes_polling_a_running_job(self):
        job = self.submit()
        job.touch(STATE_RUNNING)
        self.transport.when("squeue", stdout="4242 RUNNING\n")

        def transfer(*args, **kwargs):
            self.service.poller.tick()
            self.assertTrue(self.service.poller.timer.isActive())
            return []

        with patch("job_manager.service.fetch_results", side_effect=transfer):
            self.service.download(job)
        self.assertEqual(job.state, STATE_RUNNING)
        self.assertTrue(self.service.poller.timer.isActive())

    def test_download_error_identifies_the_job_without_requiring_its_name_in_message(self):
        job = self.submit()
        failed = []
        self.service.download_failed.connect(lambda *args: failed.append(args))
        with patch("job_manager.service.fetch_results", side_effect=OSError("connection reset")):
            self.service.download(job)
        self.assertEqual(failed, [(job.id, "connection reset")])
        self.assertFalse(self.service.download_in_flight(job.id))

    def test_completion_triggers_a_download_and_a_signal(self):
        job = self.submit()
        ready = []
        self.service.results_ready.connect(lambda job_id, paths: ready.append((job_id, paths)))

        self.transport.clear_rules()
        self.transport.when("squeue", stdout="")
        self.transport.when(SENTINEL_NAME, stdout="@@MOLEDITPY@@\n0\n")
        self.transport.when("ls -p", stdout="mol.out\njob.log\n")
        self.service.poller.tick(force=True)

        self.assertEqual(job.state, STATE_DONE)
        self.assertTrue(job.downloaded)
        self.assertEqual(len(ready), 1)
        self.assertTrue(all(os.path.exists(p) for p in job.downloaded_files))

    def test_only_the_download_at_a_jobs_end_counts_as_automatic(self):
        # A file the user downloads (File Browser's Open) is opened by what
        # they used; the automatic signal as well loaded it a second time.
        job = self.submit()
        automatic = []
        self.service.auto_results_ready.connect(lambda job_id, paths: automatic.append(job_id))
        with patch("job_manager.service.fetch_results", return_value=[]):
            self.service.download(job, names=["mol.out"])
        self.assertEqual(automatic, [])

        self.transport.clear_rules()
        self.transport.when("squeue", stdout="")
        self.transport.when(SENTINEL_NAME, stdout="@@MOLEDITPY@@\n0\n")
        self.transport.when("ls -p", stdout="mol.out\n")
        self.service.poller.tick(force=True)
        self.assertEqual(automatic, [job.id])

    def finish(self, listing="mol.out\n"):
        self.transport.clear_rules()
        self.transport.when("squeue", stdout="")
        self.transport.when(SENTINEL_NAME, stdout="@@MOLEDITPY@@\n0\n")
        self.transport.when("ls -p", stdout=listing)
        self.service.poller.tick(force=True)

    def test_a_download_while_running_does_not_stand_in_for_the_one_at_the_end(self):
        job = self.submit()
        job.touch(STATE_RUNNING)
        snapshot = os.path.join(self.tmp, "mol.out")
        with open(snapshot, "w", encoding="utf-8") as handle:
            handle.write("half written\n")
        with patch("job_manager.service.fetch_results", return_value=[snapshot]):
            self.service.download(job)
        self.assertEqual(job.downloaded_files, [snapshot])
        self.assertFalse(job.downloaded)

        automatic = []
        self.service.auto_results_ready.connect(lambda job_id, paths: automatic.append(job_id))
        self.finish()
        self.assertEqual(job.state, STATE_DONE)
        self.assertEqual(automatic, [job.id])
        self.assertTrue(job.downloaded)

    def test_a_job_ending_during_a_running_download_is_downloaded_after_it(self):
        job = self.submit()
        job.touch(STATE_RUNNING)
        automatic = []
        self.service.auto_results_ready.connect(lambda job_id, paths: automatic.append(job_id))
        snapshot = os.path.join(self.tmp, "mol.out")
        with open(snapshot, "w", encoding="utf-8") as handle:
            handle.write("half written\n")

        def transfer(*args, **kwargs):
            # The job's own download is refused here: this one is in flight.
            self.finish()
            self.assertEqual(automatic, [])
            return [snapshot]

        with patch("job_manager.service.fetch_results", side_effect=transfer):
            self.service.download(job)
        self.assertEqual(job.state, STATE_DONE)
        self.assertEqual(automatic, [job.id])
        self.assertTrue(job.downloaded)

    def test_a_failed_download_while_running_does_not_lose_the_one_at_the_end(self):
        job = self.submit()
        job.touch(STATE_RUNNING)
        automatic = []
        self.service.auto_results_ready.connect(lambda job_id, paths: automatic.append(job_id))

        calls = []

        def transfer(*args, **kwargs):
            calls.append(job.state)
            if len(calls) > 1:
                return []
            self.finish()
            raise OSError("connection reset")

        with patch("job_manager.service.fetch_results", side_effect=transfer):
            self.service.download(job)
        self.assertEqual(len(calls), 2)
        self.assertEqual(job.state, STATE_DONE)
        self.assertEqual(automatic, [job.id])

    def test_no_auto_download_when_disabled(self):
        job = self.submit(preset=make_preset(auto_download=False))
        self.transport.clear_rules()
        self.transport.when("squeue", stdout="")
        self.transport.when(SENTINEL_NAME, stdout="@@MOLEDITPY@@\n0\n")
        self.service.poller.tick(force=True)
        self.assertEqual(job.state, STATE_DONE)
        self.assertFalse(job.downloaded)

    def test_a_failed_job_leaves_the_wrapper_log_on_the_host(self):
        # It is this plugin's file, not a result. Log reads it where it
        # lives, and the download chooser lists it for anyone who wants it.
        job = self.submit()
        self.transport.clear_rules()
        self.transport.when("squeue", stdout="")
        self.transport.when(SENTINEL_NAME, stdout="@@MOLEDITPY@@\n1\n")
        self.transport.when("ls -p", stdout="job.log\n")
        self.service.poller.tick(force=True)
        self.assertEqual(job.state, STATE_FAILED)
        self.assertEqual(job.downloaded_files, [])

    def test_download_restores_the_previous_state(self):
        job = self.submit()
        job.touch(STATE_DONE)
        self.transport.clear_rules()
        self.transport.when("ls -p", stdout="mol.out\n")
        self.service.download(job)
        self.assertEqual(job.state, STATE_DONE)

    def test_download_failure_is_reported_and_does_not_strand_the_state(self):
        job = self.submit()
        job.touch(STATE_DONE)
        errors = []
        self.service.error.connect(errors.append)

        def exploding(host):
            raise RuntimeError("connection reset")

        self.service.transport_for = exploding
        self.service.download(job)
        self.assertEqual(job.state, STATE_DONE)
        self.assertTrue(errors)

    def test_download_without_a_host_profile_is_reported(self):
        job = self.submit()
        self.store.remove_host(self.host.id)
        errors = []
        self.service.error.connect(errors.append)
        self.service.download(job)
        self.assertTrue(errors)


class TestCancel(ServiceTestCase):
    def test_cancel_marks_the_job(self):
        job = self.submit()
        self.service.cancel(job)
        self.assertEqual(job.state, STATE_CANCELLED)
        self.assertTrue(self.transport.ran("scancel 4242"))

    def test_a_job_that_is_not_active_is_left_alone(self):
        job = self.submit()
        job.state = "UPLOADING"
        errors = []
        self.service.error.connect(errors.append)
        self.service.cancel(job)
        self.assertEqual(job.state, "UPLOADING")
        self.assertTrue(errors)

    def test_cancel_without_a_host_is_reported(self):
        job = self.submit()
        self.store.remove_host(self.host.id)
        errors = []
        self.service.error.connect(errors.append)
        self.service.cancel(job)
        self.assertTrue(errors)


class TestTail(ServiceTestCase):
    def test_tail_emits_the_log(self):
        job = self.submit()
        self.transport.clear_rules()
        self.transport.when("tail", stdout="SCF converged\n")
        received = []
        self.service.log_ready.connect(received.append)
        self.service.tail(job)
        self.assertEqual(received, ["SCF converged\n"])

    def test_tail_without_a_host_is_reported(self):
        job = self.submit()
        self.store.remove_host(self.host.id)
        errors = []
        self.service.error.connect(errors.append)
        self.service.tail(job)
        self.assertTrue(errors)


class TestPasswords(ServiceTestCase):
    def test_password_is_kept_in_memory_only(self):
        self.service.set_password(self.host.id, "hunter2")
        self.assertTrue(self.service.has_password(self.host.id))
        with open(self.store.settings_path, encoding="utf-8") as handle:
            self.assertNotIn("hunter2", handle.read())

    def test_clearing_a_password(self):
        self.service.set_password(self.host.id, "x")
        self.service.set_password(self.host.id, "")
        self.assertFalse(self.service.has_password(self.host.id))


class TestHousekeeping(ServiceTestCase):
    def test_remove_job(self):
        job = self.submit()
        self.service.remove_job(job.id)
        self.assertNotIn(job.id, self.store.jobs)

    def test_host_error_is_surfaced_with_the_host_name(self):
        messages = []
        self.service.message.connect(messages.append)
        self.service._on_host_error(self.host.id, "timed out")
        self.assertIn("testcluster", messages[0])

    def test_a_state_change_for_an_unknown_job_is_ignored(self):
        self.service._on_job_state_changed("ghost", STATE_RUNNING)

    def test_shutdown_is_idempotent(self):
        self.service.shutdown()
        self.service.shutdown()


class TestJobServerRouting(ServiceTestCase):
    """A Job Server host reads through its backend, never an SSH transport."""

    def setUp(self):
        super().setUp()
        from job_manager.models import BACKEND_JOB_SERVER

        self.server = make_host(id="server1", name="myserver", backend=BACKEND_JOB_SERVER)
        self.store.add_host(self.server)
        self.job = Job(id="sj1", name="sjob", host_id="server1", remote_job_id="abc")
        self.backend = MagicMock()
        patcher = patch("job_manager.server_backend.backend_for", return_value=self.backend)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.service.transport_for = lambda host: self.fail("SSH transport used")

    def test_fetching_one_file_goes_to_the_job_cache(self):
        self.backend.fetch_file.side_effect = lambda job, name, target: target
        fetched, errors = [], []
        self.service.fetch_file_to_cache(self.job, "out/result.txt", fetched.append, errors.append)
        self.assertEqual(errors, [])
        name, target = self.backend.fetch_file.call_args.args[1:]
        self.assertEqual(name, "out/result.txt")
        self.assertEqual(target, os.path.join(self.store.cache_dir("sj1"), "out", "result.txt"))
        self.assertEqual(fetched, [target])

    def test_the_log_tail_comes_from_the_backend(self):
        self.backend.tail.return_value = "SCF converged\n"
        received = []
        self.service.log_ready.connect(received.append)
        self.service.tail(self.job, 50)
        self.backend.tail.assert_called_once_with(self.job, 50)
        self.assertEqual(received, ["SCF converged\n"])

    def test_a_file_tail_comes_from_the_backend(self):
        self.backend.tail_file.return_value = "last lines\n"
        received = []
        self.service.tail_file(self.job, "job.out", 20, on_done=received.append)
        self.backend.tail_file.assert_called_once_with(self.job, "job.out", 20)
        self.assertEqual(received, ["last lines\n"])


if __name__ == "__main__":
    unittest.main()
