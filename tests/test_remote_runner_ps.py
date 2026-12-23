"""The PowerShell runner, executed as a real process.

This is a second implementation of the queue, in a second language, and the
guarantees it has to keep are the same ones: run in order, never dispatch twice,
respect the limits, honour a dependency, hold on pause, and -- the delicate one
-- exit as soon as the queue empties without ever dropping a job enqueued in
that instant.

The bash suite proves those for bash. Nothing about that carries over, so they
are proved again here by running it.
"""

import base64
import os
import shutil
import subprocess
import tempfile
import time
import unittest

from job_manager.remote_runner_ps import _join

from job_manager.remote_runner import (
    CORES_NAME,
    MEMORY_NAME,
    VERSION_NAME,
    PAUSED_NAME,
    SLOTS_NAME,
    STATUS_BLOCKED,
    SUBDIRS,
    entry_name,
    next_sequence,
    parse_entry,
    parse_listing,
)
from job_manager.remote_runner_ps import (
    ENTRY_SUFFIX,
    RUNNER_SCRIPT_NAME,
    build_job_script,
    build_runner_script,
    ensure_runner_command,
    force_command,
    is_paused_command,
    pause_command,
    prepare_command,
    runner_script_name,
    setup_command,
    store_version_command,
)

from .runner_support import REAL_PROCESS_TIMEOUT, kill_dispatched_jobs

POWERSHELL = shutil.which("pwsh") or shutil.which("powershell")

#: The runner is Windows-only by construction -- it builds `running\entry`
#: paths and cancels with taskkill, because it exists for the machine that has
#: no POSIX shell. GitHub's Ubuntu images ship pwsh, so "is there a PowerShell"
#: ran it on Linux, where a backslash is not a separator.
ON_WINDOWS = os.name == "nt" and POWERSHELL is not None

#: PowerShell starts processes far more slowly than bash, so "busy" has to
#: outlast a couple of launches for the intermediate states to be seen.
POLL = 0.15
BUSY = 0.6


class RunnerHarness(unittest.TestCase):
    """A runner directory on disk, driven exactly as the plugin drives it."""

    def setUp(self):
        if not ON_WINDOWS:
            self.skipTest("the PowerShell runner needs Windows, not just a PowerShell")
        self.tmp = tempfile.mkdtemp(prefix="ps_runner_")
        self.addCleanup(self._cleanup)
        self.dir = os.path.join(self.tmp, "runner")
        self.jobs = os.path.join(self.tmp, "jobs")
        for name in SUBDIRS:
            os.makedirs(os.path.join(self.dir, name), exist_ok=True)
        os.makedirs(self.jobs, exist_ok=True)
        self.script_path = os.path.join(self.dir, RUNNER_SCRIPT_NAME)
        self._write(self.script_path, build_runner_script(self.dir, poll_seconds=POLL))
        self.processes = []
        # A fixed budget, as in the bash harness, so the runner never asks
        # CIM for the machine's cores and memory on each dispatch pass. Tests
        # about budgets set their own.
        self.set_limit(CORES_NAME, 4)
        self.set_limit(MEMORY_NAME, 0)

    def _cleanup(self):
        for process in self.processes:
            if process.poll() is None:
                process.kill()
            try:
                process.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                pass
            if process.stderr:
                process.stderr.close()
        kill_dispatched_jobs(self.dir)
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def _write(path: str, text: str) -> None:
        with open(path, "w", encoding="ascii", newline="") as handle:
            handle.write(text)

    def set_limit(self, name: str, value) -> None:
        self._write(os.path.join(self.dir, name), f"{value}\r\n")

    def enqueue(
        self,
        job_id: str,
        body: str,
        cores: int = 1,
        after: str = "",
        require_success: bool = True,
        priority: int = 0,
    ) -> str:
        """Write a job's wrapper and queue a script for it, as the plugin does."""
        job_dir = os.path.join(self.jobs, job_id)
        os.makedirs(job_dir, exist_ok=True)
        self._write(os.path.join(job_dir, "wrapper.ps1"), body + "\r\n")

        existing = []
        for name in ("held", "queue", "running", "done"):
            existing += os.listdir(os.path.join(self.dir, name))
        entry = entry_name(next_sequence(existing), job_id, ENTRY_SUFFIX)

        self._write(
            os.path.join(self.dir, "tmp", entry),
            build_job_script(
                job_dir,
                "wrapper.ps1",
                "job.log",
                entry=entry,
                directory=self.dir,
                job_name=job_id,
                after_job_id=after,
                require_success=require_success,
                cores=cores,
                priority=priority,
            ),
        )
        # tmp then move, exactly as the real submission does: the runner must
        # never be able to start a half-written script.
        os.replace(os.path.join(self.dir, "tmp", entry), os.path.join(self.dir, "queue", entry))
        return entry

    def start_runner(self):
        process = subprocess.Popen(
            [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", self.script_path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.processes.append(process)
        os.makedirs(os.path.join(self.dir, "lock"), exist_ok=True)
        return process

    def wait_for(self, predicate, timeout: float = REAL_PROCESS_TIMEOUT, what: str = "condition"):
        """See the bash harness: a bound to give up at, not an expected duration."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return True
            process = self.processes[-1] if self.processes else None
            # Checked again once it has exited: the runner may have done what
            # was waited for -- or the wait may be for its exit -- between
            # the check above and this one. Failing then failed a passing run.
            if process is not None and process.poll() is not None and not predicate():
                stderr = (process.stderr.read() if process.stderr else "").strip()
                self.fail(
                    f"runner exited with rc={process.returncode} while waiting for {what}; "
                    f"queue={self.listing()}; stderr={stderr!r}"
                )
            time.sleep(0.1)
        self.fail(f"timed out waiting for {what}; queue={self.listing()}")

    def listing(self) -> dict:
        lines = []
        for name in ("held", "queue", "running", "done"):
            for entry in sorted(os.listdir(os.path.join(self.dir, name))):
                lines.append(f"{name} {entry}")
        return parse_listing("\n".join(lines))

    def status(self, entry: str) -> str:
        path = os.path.join(self.dir, "status", entry)
        try:
            with open(path, "rb") as handle:
                raw = handle.read()
        except FileNotFoundError:
            return ""
        except PermissionError:
            # Windows shares files far less freely than POSIX: catching the
            # instant PowerShell has this open for writing is a sharing
            # violation, not a result. Poll again.
            return ""
        # Bytes on purpose: a BOM here is the bug being guarded against.
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "status file has a UTF-8 BOM")
        return raw.decode("ascii", "replace").strip()

    def marker(self, name: str) -> str:
        return os.path.join(self.tmp, name)


class TestItRunsWhatIsQueued(RunnerHarness):
    def test_a_queued_job_runs_and_records_its_exit_code(self):
        entry = self.enqueue("aaa", f"New-Item -ItemType File -Path '{self.marker('ran')}'")

        self.start_runner()

        self.wait_for(lambda: os.path.exists(self.marker("ran")), what="the job to run")
        self.wait_for(lambda: self.status(entry) == "0", what="the exit code")

    def test_a_failing_job_records_its_real_exit_code(self):
        entry = self.enqueue("bbb", "exit 3")

        self.start_runner()

        self.wait_for(lambda: self.status(entry) == "3", what="rc=3")

    def test_the_jobs_output_lands_in_its_own_log(self):
        # The queued script runs with the *runner's* working directory, so a
        # relative wrapper or log path would be resolved in the wrong place.
        entry = self.enqueue("ccc", "Write-Output 'hello from the job'")
        log = os.path.join(self.jobs, "ccc", "job.log")

        self.start_runner()

        self.wait_for(lambda: self.status(entry) == "0", what="the job to finish")
        self.wait_for(lambda: os.path.exists(log), what="the log to be written")
        with open(log, "rb") as handle:
            raw = handle.read()

        # Bytes, because the bug this guards was an encoding one: `>` in
        # Windows PowerShell 5.1 is Out-File, which writes UTF-16 with a BOM,
        # and the log came back in an encoding nothing downstream can read.
        self.assertFalse(raw.startswith(b"\xff\xfe"), "the log is UTF-16")
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "the log has a UTF-8 BOM")
        self.assertIn(b"hello from the job", raw)

    def test_a_queue_under_the_home_directory_written_with_a_tilde(self):
        # The default root on a remote Windows host. The helper, the queue
        # entry and the wrapper are each started as a new PowerShell, whose
        # -File takes "~" literally. The folder has a space as well.
        def powershell(command):
            encoded = base64.b64encode(command.encode("utf-16-le")).decode("ascii")
            result = subprocess.run(
                [POWERSHELL, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                capture_output=True,
                text=True,
                timeout=REAL_PROCESS_TIMEOUT,
            )
            return result.stdout.strip()

        base = tempfile.mkdtemp(prefix="moleditpy test ", dir=powershell("(Resolve-Path ~).Path"))
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        tilde = "~/" + os.path.basename(base)
        shutil.copytree(self.dir, os.path.join(base, "runner"))
        self.dir = os.path.join(base, "runner")
        script = build_runner_script(f"{tilde}/runner", poll_seconds=POLL)
        self._write(os.path.join(self.dir, RUNNER_SCRIPT_NAME), script)
        os.makedirs(os.path.join(base, "job"))
        self._write(os.path.join(base, "job", "wrapper.ps1"), "Write-Output 'ran'\r\nexit 3\r\n")
        entry = entry_name(1, "aaa", ENTRY_SUFFIX)
        self._write(
            os.path.join(self.dir, "queue", entry),
            build_job_script(
                f"{tilde}/job", "wrapper.ps1", "job.log", entry=entry, directory=f"{tilde}/runner"
            ),
        )

        started = powershell(ensure_runner_command(f"{tilde}/runner", RUNNER_SCRIPT_NAME))

        self.assertEqual(started, "started")
        self.wait_for(lambda: self.status(entry) == "3", what="the job's exit code")
        with open(os.path.join(base, "job", "job.log"), "rb") as handle:
            self.assertIn(b"ran", handle.read())
        lock = os.path.join(self.dir, "lock")
        self.wait_for(lambda: not os.path.isdir(lock), what="the runner to exit")

    def test_jobs_run_in_queue_order(self):
        for name in ("aaa", "bbb", "ccc"):
            self.enqueue(name, f"Add-Content -Path '{self.marker('order')}' -Value '{name}'")
        self.set_limit(SLOTS_NAME, 1)

        self.start_runner()

        self.wait_for(
            lambda: len(self.listing()) == 3 and all(v == "done" for v in self.listing().values()),
            # Three serial PowerShell launches need the combined per-job budget,
            # especially while the rest of the suite also starts real shells.
            timeout=45.0,
            what="all three to finish",
        )
        with open(self.marker("order"), encoding="ascii") as handle:
            self.assertEqual(handle.read().split(), ["aaa", "bbb", "ccc"])

    def test_a_job_that_wrote_its_exit_code_frees_its_slot_at_once(self):
        # The bash runner's twin: over once the status is written, whether or
        # not the process has gone yet. A live process stands in for it.
        import sys

        lingering = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(lingering.wait, 10)
        self.addCleanup(lingering.kill)
        first = self.enqueue("aaa", "exit 0")
        os.replace(os.path.join(self.dir, "queue", first), os.path.join(self.dir, "running", first))
        self._write(os.path.join(self.dir, "pids", first), f"{lingering.pid}\r\n")
        self._write(os.path.join(self.dir, "status", first), "0\r\n")
        self.enqueue("bbb", f"New-Item -ItemType File -Path '{self.marker('ran')}' | Out-Null")
        self.set_limit(SLOTS_NAME, 1)

        self.start_runner()

        self.wait_for(lambda: os.path.exists(self.marker("ran")), what="bbb to get the slot")
        self.assertEqual(self.listing()["aaa"], "done")
        self.assertIsNone(lingering.poll(), "the stand-in process ended early")

    def test_it_exits_once_the_queue_empties(self):
        self.enqueue("aaa", "exit 0")

        process = self.start_runner()

        self.wait_for(lambda: process.poll() is not None, what="the runner to exit")
        self.assertFalse(os.path.isdir(os.path.join(self.dir, "lock")))

    def test_the_lock_holds_this_runners_own_pid_not_a_jobs(self):
        # $pid is an automatic variable in PowerShell; a runner that stored a
        # job's id in it would reap whichever process happened to match.
        self.enqueue("aaa", f"Start-Sleep -Seconds {BUSY}")
        process = self.start_runner()
        entry = entry_name(1, "aaa", ENTRY_SUFFIX)
        pid_file = os.path.join(self.dir, "pids", entry)
        # The pid is recorded just after the claim, so "running" appears first.
        self.wait_for(lambda: os.path.exists(pid_file), what="aaa's pid to be recorded")

        with open(pid_file, encoding="ascii") as handle:
            job_pid = handle.read().strip()

        self.assertTrue(job_pid.isdigit(), job_pid)
        self.assertNotEqual(job_pid, str(process.pid))


class TestTheLimits(RunnerHarness):
    def test_the_slot_limit_is_respected(self):
        for name in ("aaa", "bbb", "ccc"):
            self.enqueue(name, f"Start-Sleep -Seconds {BUSY}")
        self.set_limit(SLOTS_NAME, 2)

        self.start_runner()

        self.wait_for(
            lambda: sum(1 for v in self.listing().values() if v == "running") == 2,
            what="two jobs to be running",
        )
        time.sleep(BUSY / 4)
        self.assertLessEqual(sum(1 for v in self.listing().values() if v == "running"), 2)

    def test_cores_are_counted_not_just_jobs(self):
        self.enqueue("aaa", f"Start-Sleep -Seconds {BUSY}", cores=3)
        self.enqueue("bbb", f"Start-Sleep -Seconds {BUSY}", cores=3)
        self.set_limit(SLOTS_NAME, 8)
        self.set_limit(CORES_NAME, 4)

        self.start_runner()

        self.wait_for(lambda: self.listing().get("aaa") == "running", what="the first job")
        time.sleep(BUSY / 4)
        self.assertNotEqual(self.listing().get("bbb"), "running")

    def test_small_jobs_fit_alongside_each_other(self):
        self.enqueue("aaa", f"Start-Sleep -Seconds {BUSY}", cores=2)
        self.enqueue("bbb", f"Start-Sleep -Seconds {BUSY}", cores=2)
        self.set_limit(SLOTS_NAME, 8)
        self.set_limit(CORES_NAME, 4)

        self.start_runner()

        self.wait_for(
            lambda: sum(1 for v in self.listing().values() if v == "running") == 2,
            what="both jobs to run at once",
        )

    def test_a_job_larger_than_the_machine_still_runs(self):
        entry = self.enqueue("aaa", "exit 0", cores=99)
        self.set_limit(CORES_NAME, 4)

        self.start_runner()

        self.wait_for(lambda: self.status(entry) == "0", what="the oversized job")


class TestDependencies(RunnerHarness):
    def test_a_dependent_job_waits_for_its_predecessor(self):
        self.enqueue(
            "aaa",
            f"Start-Sleep -Seconds {BUSY / 2}; Add-Content -Path '{self.marker('order')}' -Value 'aaa'",
        )
        self.enqueue("bbb", f"Add-Content -Path '{self.marker('order')}' -Value 'bbb'", after="aaa")
        self.set_limit(SLOTS_NAME, 4)

        self.start_runner()

        self.wait_for(lambda: self.listing().get("bbb") == "done", what="the dependent job")
        with open(self.marker("order"), encoding="ascii") as handle:
            self.assertEqual(handle.read().split(), ["aaa", "bbb"])

    def test_a_failed_predecessor_blocks_the_job_behind_it(self):
        self.enqueue("aaa", "exit 1")
        entry = self.enqueue(
            "bbb", f"New-Item -ItemType File -Path '{self.marker('ran')}'", after="aaa"
        )

        self.start_runner()

        self.wait_for(lambda: self.status(entry) == STATUS_BLOCKED, what="bbb to be blocked")
        self.assertFalse(os.path.exists(self.marker("ran")))

    def test_a_failed_predecessor_releases_it_when_success_is_not_required(self):
        self.enqueue("aaa", "exit 1")
        self.enqueue(
            "bbb",
            f"New-Item -ItemType File -Path '{self.marker('ran')}'",
            after="aaa",
            require_success=False,
        )

        self.start_runner()

        self.wait_for(lambda: os.path.exists(self.marker("ran")), what="bbb to run")

    def test_waiting_on_a_job_that_was_never_queued_does_not_hang_the_runner(self):
        entry = self.enqueue("bbb", "exit 0", after="nosuchjob")

        process = self.start_runner()

        self.wait_for(lambda: self.status(entry) == STATUS_BLOCKED, what="bbb blocked")
        self.wait_for(lambda: process.poll() is not None, what="the runner to exit")


class TestPause(RunnerHarness):
    def test_pausing_holds_the_queue(self):
        open(os.path.join(self.dir, PAUSED_NAME), "w").close()
        self.enqueue("aaa", f"New-Item -ItemType File -Path '{self.marker('ran')}'")

        self.start_runner()

        time.sleep(BUSY / 2)
        self.assertFalse(os.path.exists(self.marker("ran")))
        self.assertEqual(self.listing().get("aaa"), "queue")

    def test_resuming_lets_it_move_again(self):
        paused = os.path.join(self.dir, PAUSED_NAME)
        open(paused, "w").close()
        self.enqueue("aaa", f"New-Item -ItemType File -Path '{self.marker('ran')}'")
        self.start_runner()
        time.sleep(BUSY / 2)

        os.remove(paused)

        self.wait_for(lambda: os.path.exists(self.marker("ran")), what="the job to run")

    def run_command(self, command: str):
        """Run one of the plugin's own commands, as the transport would."""
        return subprocess.run(
            [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
            capture_output=True,
            text=True,
            timeout=15,
        )

    def test_the_plugins_own_pause_command_holds_the_queue(self):
        # The tests above make the flag by hand, which says nothing about
        # whether pause_command writes it. That command is what the checkbox
        # sends, and it is a PowerShell string, not a file operation.
        self.enqueue("aaa", f"New-Item -ItemType File -Path '{self.marker('ran')}'")

        self.assertEqual(self.run_command(pause_command(self.dir, True)).returncode, 0)
        self.start_runner()

        time.sleep(BUSY / 2)
        self.assertFalse(os.path.exists(self.marker("ran")))
        self.assertEqual(self.listing().get("aaa"), "queue")

    def test_the_plugins_own_resume_command_releases_it(self):
        self.enqueue("aaa", f"New-Item -ItemType File -Path '{self.marker('ran')}'")
        self.run_command(pause_command(self.dir, True))
        self.start_runner()
        time.sleep(BUSY / 2)

        self.run_command(pause_command(self.dir, False))

        self.wait_for(lambda: os.path.exists(self.marker("ran")), what="the job to run")

    def test_the_state_the_plugin_reads_back_matches_reality(self):
        # queue_paused() parses this, and the two flavours must answer with the
        # same two words or the checkbox means different things per platform.
        self.run_command(pause_command(self.dir, True))
        held = self.run_command(is_paused_command(self.dir))
        self.run_command(pause_command(self.dir, False))
        moving = self.run_command(is_paused_command(self.dir))

        self.assertEqual(held.stdout.strip(), PAUSED_NAME)
        self.assertEqual(moving.stdout.strip(), "running")

    def test_pausing_a_host_that_has_never_run_a_queue_works(self):
        fresh = os.path.join(self.tmp, "never_used")

        self.run_command(prepare_command(fresh))
        self.assertEqual(self.run_command(pause_command(fresh, True)).returncode, 0)

        self.assertTrue(os.path.exists(os.path.join(fresh, PAUSED_NAME)))

    def test_pausing_does_not_kill_a_running_job(self):
        self.enqueue(
            "aaa",
            f"Start-Sleep -Seconds {BUSY}; New-Item -ItemType File -Path '{self.marker('done')}'",
        )
        self.start_runner()
        self.wait_for(lambda: self.listing().get("aaa") == "running", what="aaa running")

        open(os.path.join(self.dir, PAUSED_NAME), "w").close()

        self.wait_for(lambda: os.path.exists(self.marker("done")), what="aaa to finish anyway")


class TestTheSetupCommand(RunnerHarness):
    """One call in place of four, and it must really do all four things."""

    def run_command(self, command: str):
        return subprocess.run(
            [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
            capture_output=True,
            text=True,
            timeout=15,
        )

    def test_it_prepares_the_directories_and_writes_both_limits(self):
        fresh = os.path.join(self.tmp, "fresh")

        result = self.run_command(setup_command(fresh, 3, 9))

        self.assertEqual(result.returncode, 0, result.stderr)
        for name in SUBDIRS:
            self.assertTrue(os.path.isdir(os.path.join(fresh, name)), name)
        with open(os.path.join(fresh, SLOTS_NAME)) as handle:
            self.assertEqual(handle.read().strip(), "3")
        with open(os.path.join(fresh, CORES_NAME)) as handle:
            self.assertEqual(handle.read().strip(), "9")

    def test_a_fresh_host_reports_no_runner_script(self):
        # An empty answer is what makes the first submission upload one.
        fresh = os.path.join(self.tmp, "fresh")
        self.assertEqual(self.run_command(setup_command(fresh, 1, 0)).stdout.strip(), "")

    def test_a_stored_version_comes_back_out(self):
        fresh = os.path.join(self.tmp, "fresh")
        self.run_command(setup_command(fresh, 1, 0))
        self.run_command(store_version_command(fresh, "abc123"))
        # The version names a script that has to exist; reporting one
        # whose file is gone would skip the upload and start nothing.
        open(os.path.join(fresh, runner_script_name("abc123")), "w").close()

        again = self.run_command(setup_command(fresh, 1, 0))

        self.assertEqual(again.stdout.strip().splitlines()[-1], "abc123")

    def test_a_version_whose_script_is_gone_is_not_reported(self):
        fresh = os.path.join(self.tmp, "fresh")
        self.run_command(setup_command(fresh, 1, 0))
        self.run_command(store_version_command(fresh, "abc123"))

        self.assertEqual(self.run_command(setup_command(fresh, 1, 0)).stdout.strip(), "")

    def test_an_upgrade_leaves_the_old_script_alone(self):
        # A runner already up holds that file open and is reading it as it
        # goes; replacing it underneath is how a queue starts misbehaving.
        fresh = os.path.join(self.tmp, "fresh")
        self.run_command(setup_command(fresh, 1, 0))
        old = os.path.join(fresh, runner_script_name("1111"))
        with open(old, "w") as handle:
            handle.write("# v1\n")
        self.run_command(store_version_command(fresh, "1111"))

        with open(os.path.join(fresh, runner_script_name("2222")), "w") as handle:
            handle.write("# v2\n")
        self.run_command(store_version_command(fresh, "2222"))

        self.assertTrue(os.path.exists(old))
        with open(old) as handle:
            self.assertEqual(handle.read().strip(), "# v1")

    def test_the_version_file_has_no_byte_order_mark(self):
        # Set-Content writes one with most encodings in Windows PowerShell 5.1,
        # and a BOM in front of the version never matches what is compared.
        fresh = os.path.join(self.tmp, "fresh")
        self.run_command(setup_command(fresh, 1, 0))
        self.run_command(store_version_command(fresh, "abc123"))

        with open(os.path.join(fresh, VERSION_NAME), "rb") as handle:
            self.assertFalse(handle.read().startswith(b"\xef\xbb\xbf"))

    def test_rerunning_it_is_safe(self):
        fresh = os.path.join(self.tmp, "fresh")
        self.run_command(setup_command(fresh, 2, 4))

        result = self.run_command(setup_command(fresh, 2, 4))

        self.assertEqual(result.returncode, 0, result.stderr)


class TestEntryNames(unittest.TestCase):
    """Shared with the bash flavour on purpose: the two must not disagree."""

    def test_a_powershell_entry_round_trips(self):
        entry = entry_name(7, "a1b2", ENTRY_SUFFIX)

        self.assertTrue(entry.endswith(".ps1"))
        self.assertEqual(parse_entry(entry), (7, "a1b2"))

    def test_both_flavours_sort_and_parse_the_same_way(self):
        self.assertEqual(
            parse_entry(entry_name(3, "abc", ".sh")),
            parse_entry(entry_name(3, "abc", ".ps1")),
        )

    def test_a_listing_of_powershell_entries_is_understood(self):
        stdout = f"running {entry_name(1, 'aaa', ENTRY_SUFFIX)}"

        self.assertEqual(parse_listing(stdout), {"aaa": "running"})


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(ON_WINDOWS, "the PowerShell probe needs Windows")
class TestTheProbeAgreesWithBash(unittest.TestCase):
    """Two languages asking one machine must not give two answers."""

    def run_ps(self, command: str) -> str:
        return subprocess.run(
            [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
            capture_output=True,
            text=True,
            timeout=15,
        ).stdout

    def test_it_reports_physical_cores_not_threads(self):
        from job_manager.remote_runner import parse_probe
        from job_manager.remote_runner_ps import probe_command

        cores, memory, threads = parse_probe(self.run_ps(probe_command()))

        self.assertGreaterEqual(cores, 1)
        # Some Windows CI images expose no CIM provider; parse_probe documents
        # zero as the explicit "unavailable" value in that case.
        self.assertGreaterEqual(memory, 0)
        self.assertLessEqual(cores, threads)

    def test_both_flavours_report_the_same_machine(self):
        # The bash and PowerShell backends can both drive a Windows box (Git
        # Bash, WSL), and a host that reports 8 cores to one and 12 to the
        # other would schedule differently depending on which was chosen.
        from job_manager import remote_runner, remote_runner_ps

        from .bash_support import find_bash

        bash = find_bash()
        if not bash:
            self.skipTest("no bash to compare against")

        # Git Bash can run in a CPU-limited compatibility environment on Windows,
        # while PowerShell sees the host topology. In that case these are not
        # two probes of the same execution environment, so comparison is invalid.
        if os.name == "nt" and "\\git\\" in os.path.normcase(bash).replace("/", "\\"):
            self.skipTest("Git Bash and PowerShell expose different CPU topologies")
        from_bash = subprocess.run(
            [bash, "-c", remote_runner.probe_command()],
            capture_output=True,
            text=True,
            timeout=15,
        ).stdout
        from_ps = self.run_ps(remote_runner_ps.probe_command())

        self.assertEqual(
            remote_runner.parse_probe(from_bash)[:1],
            remote_runner.parse_probe(from_ps)[:1],
        )


class TestPathsGivenToANewPowerShell(unittest.TestCase):
    """What Start-Process is handed, checked without a PowerShell.

    It joins -ArgumentList with spaces and quotes nothing, and the -File of the
    new process does not know "~": a job folder with a space, and the default
    root of a remote host, each left the job PENDING for ever.
    """

    def commands(self, root):
        from job_manager.schedulers import get_scheduler

        entry = entry_name(1, "aaa", ENTRY_SUFFIX)
        return {
            "job": build_job_script(
                f"{root}/job", "wrapper.ps1", "job.log", entry=entry, directory=f"{root}/runner"
            ),
            "runner": build_runner_script(f"{root}/runner"),
            "ensure": ensure_runner_command(f"{root}/runner", RUNNER_SCRIPT_NAME),
            "force": force_command(f"{root}/runner", entry),
            "no helper": get_scheduler("windows")._launch_command("wrapper.ps1", "job.log"),
        }

    def test_the_script_path_is_in_double_quotes(self):
        for name, command in self.commands("C:/Users/First Last").items():
            with self.subTest(command=name):
                self.assertEqual(command.count("Start-Process -FilePath"), 1)
                self.assertRegex(command, r"""'-File',\('"' \+ \(Join-Path \$\w+ .+\) \+ '"'\) -""")

    def test_no_path_is_handed_over_as_it_was_typed(self):
        for name, command in self.commands("~").items():
            with self.subTest(command=name):
                start = command.split("Start-Process -FilePath")[1].split("-WindowStyle")[0]
                self.assertNotIn("~", start)
                self.assertRegex(command, r"\$\w+ = \(Get-Location\)\.(ProviderPath|Path)")


class TestTheWindowsPathJoiner(unittest.TestCase):
    """``_join`` builds every path the PowerShell queue addresses."""

    def test_it_joins_the_ordinary_case(self):
        self.assertEqual(_join("C:/jobs", "status", "e.ps1"), r"C:\jobs\status\e.ps1")

    def test_it_accepts_either_separator(self):
        self.assertEqual(_join(r"C:\jobs", "queue/e.ps1"), r"C:\jobs\queue\e.ps1")

    def test_a_trailing_separator_is_not_doubled(self):
        self.assertEqual(_join("C:/jobs/", "queue"), r"C:\jobs\queue")

    def test_an_empty_first_part_does_not_eat_the_next_one(self):
        # It used to: the head was read from parts[0] while the rest were
        # numbered from the filtered list, so "status" disappeared and the
        # queue's status file was addressed to the root of the drive.
        self.assertEqual(_join("", "status", "e.ps1"), r"status\e.ps1")

    def test_an_empty_middle_part_is_dropped(self):
        self.assertEqual(_join("a", "", "c"), r"a\c")

    def test_nothing_at_all_is_not_a_crash(self):
        self.assertEqual(_join(), "")
        self.assertEqual(_join(""), "")

    def test_an_absolute_head_stays_absolute(self):
        self.assertEqual(_join(r"\server\share", "queue"), r"\server\share\queue")
