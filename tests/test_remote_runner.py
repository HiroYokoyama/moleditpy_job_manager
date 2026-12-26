"""The remote runner, executed under a real bash.

Text assertions on generated shell have passed here before while the script was
semantically broken -- the completion sentinel looked right for two commits
after it had stopped working. So every claim about what the runner *does* is
made by running it: real processes, real files, real races.

The runner is a FIFO queue of numbered shell scripts that exits the moment the
queue empties. That exit is the delicate part: a job enqueued in the instant
between "the queue is empty" and "the lock is gone" must not be dropped.
"""

import os
import shlex
import shutil
import subprocess
import tempfile
import time
import unittest

import pytest

from job_manager.remote_runner import (
    CORES_NAME,
    MEMORY_NAME,
    PAUSED_NAME,
    RUNNER_SCRIPT_NAME,
    SLOTS_NAME,
    STATUS_BLOCKED,
    SUBDIRS,
    build_job_script,
    build_runner_script,
    cancel_command,
    ensure_runner_command,
    entry_name,
    is_paused_command,
    next_sequence,
    parse_entry,
    parse_listing,
    pause_command,
    prepare_command,
    release_command,
)

from .bash_support import bash_path, find_bash
from .runner_support import REAL_PROCESS_TIMEOUT, kill_dispatched_jobs

BASH = find_bash()

#: How briskly the runner under test dispatches, and how long a "busy" job
#: stays busy. Fast enough to keep the suite short, slow enough that a
#: loaded machine still observes the intermediate states.
POLL = 0.1
BUSY = 0.5
needs_bash = pytest.mark.skipif(BASH is None, reason="no bash on this machine")


class RunnerHarness(unittest.TestCase):
    """A runner directory on disk, driven exactly as the plugin drives it."""

    def setUp(self):
        if BASH is None:
            self.skipTest("no bash on this machine")
        self.tmp = tempfile.mkdtemp(prefix="remote_runner_")
        self.addCleanup(self._cleanup)
        self.dir = os.path.join(self.tmp, "runner")
        self.jobs = os.path.join(self.tmp, "jobs")
        for name in SUBDIRS:
            os.makedirs(os.path.join(self.dir, name), exist_ok=True)
        os.makedirs(self.jobs, exist_ok=True)
        self.script_path = os.path.join(self.dir, RUNNER_SCRIPT_NAME)
        # Sub-second, so a test does not spend its life waiting for a poll;
        # production passes RUNNER_POLL_SECONDS (5).
        with open(self.script_path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(build_runner_script(bash_path(self.dir), poll_seconds=POLL))
        self.processes = []
        # A fixed budget, so the runner never probes the machine. Probing is
        # a dozen processes per dispatch pass, and under xdist on the Windows
        # runner it left jobs queued until the wait gave up -- one test at a
        # time, each fixed on its own, until the next one in the file failed
        # the same way. Tests about budgets set their own.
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
        kill_dispatched_jobs(self.dir, shell=BASH)
        shutil.rmtree(self.tmp, ignore_errors=True)

    # --- driving it ---------------------------------------------------------

    def set_limit(self, name: str, value) -> None:
        with open(os.path.join(self.dir, name), "w", encoding="utf-8", newline="\n") as handle:
            handle.write(f"{value}\n")

    def enqueue(
        self,
        job_id: str,
        body: str,
        cores: int = 1,
        after: str = "",
        require_success: bool = True,
        priority: int = 0,
        staged: bool = False,
    ) -> str:
        """Write a job's wrapper and queue a script for it, as the plugin does.

        ``staged`` stops after the write to tmp/, leaving the move to the test.
        """
        job_dir = os.path.join(self.jobs, job_id)
        os.makedirs(job_dir, exist_ok=True)
        with open(os.path.join(job_dir, "run.sh"), "w", encoding="utf-8", newline="\n") as handle:
            handle.write(
                "#!/bin/bash\n"
                + body.replace(self.tmp, bash_path(self.tmp)).replace("\\", "/")
                + "\n"
            )

        existing = []
        for name in ("held", "queue", "running", "done"):
            existing += os.listdir(os.path.join(self.dir, name))
        entry = entry_name(next_sequence(existing), job_id)

        script = build_job_script(
            bash_path(job_dir),
            "run.sh",
            "job.log",
            entry=entry,
            directory=bash_path(self.dir),
            job_name=job_id,
            after_job_id=after,
            require_success=require_success,
            cores=cores,
            priority=priority,
        )
        # tmp/ then mv, exactly as the real submission does: the runner must
        # never be able to start a half-written script.
        temp = os.path.join(self.dir, "tmp", entry)
        with open(temp, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(script)
        if not staged:
            os.replace(temp, os.path.join(self.dir, "queue", entry))
        return entry

    def start_runner(self, env=None):
        process = subprocess.Popen(
            [BASH, "-lc", f"exec bash {shlex.quote(bash_path(self.script_path))}"],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.processes.append(process)
        os.makedirs(os.path.join(self.dir, "lock"), exist_ok=True)
        return process

    def wait_for(self, predicate, timeout: float = REAL_PROCESS_TIMEOUT, what: str = "condition"):
        """Wait until ``predicate`` holds; fail as soon as it no longer can.

        The bound is not how long the thing is expected to take. A wait returns
        the moment the condition is true and fails the moment the runner has
        exited without it, so the only wait that reaches the bound is a runner
        that is alive and stuck. Ten seconds was instead a guess at how fast a
        loaded CI machine starts a dozen processes, and it was wrong whenever
        the xdist schedule put these tests beside the other real-shell ones.
        """
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return True
            # A runner that has already exited cannot satisfy a filesystem
            # condition. Report its stderr immediately instead of spending
            # the whole timeout waiting for a marker that will never appear.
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
            time.sleep(0.05)
        self.fail(f"timed out waiting for {what}; queue={self.listing()}")

    def listing(self) -> dict:
        lines = []
        for name in ("held", "queue", "running", "done"):
            for entry in sorted(os.listdir(os.path.join(self.dir, name))):
                lines.append(f"{name} {entry}")
        return parse_listing("\n".join(lines))

    def status(self, entry: str) -> str:
        path = os.path.join(self.dir, "status", entry)
        if not os.path.exists(path):
            return ""
        with open(path, encoding="utf-8") as handle:
            return handle.read().strip()

    def marker(self, name: str) -> str:
        # Forward slashes: this path is pasted into a shell script, and a
        # Windows backslash there is an escape, not a separator.
        return os.path.join(self.tmp, name)


@needs_bash
class TestItRunsWhatIsQueued(RunnerHarness):
    def test_a_queued_job_runs_and_records_its_exit_code(self):
        entry = self.enqueue("aaa", f"touch {self.marker('ran')}; exit 0")

        self.start_runner()

        self.wait_for(lambda: os.path.exists(self.marker("ran")), what="the job to run")
        self.wait_for(lambda: self.status(entry) == "0", what="the exit code")
        # The status file is written by the job just before it exits, so the
        # runner has not necessarily reaped it yet.
        self.wait_for(lambda: self.listing()["aaa"] == "done", what="aaa to be reaped")

    def test_a_failing_job_records_its_real_exit_code(self):
        entry = self.enqueue("bbb", "exit 3")

        self.start_runner()

        self.wait_for(lambda: self.status(entry) == "3", what="rc=3")

    def test_jobs_run_in_queue_order(self):
        self.enqueue("aaa", f"echo aaa >> {self.marker('order')}")
        self.enqueue("bbb", f"echo bbb >> {self.marker('order')}")
        self.enqueue("ccc", f"echo ccc >> {self.marker('order')}")
        self.set_limit(SLOTS_NAME, 1)

        self.start_runner()

        self.wait_for(
            lambda: len(self.listing()) == 3 and all(v == "done" for v in self.listing().values()),
            what="all three to finish",
        )
        with open(self.marker("order"), encoding="utf-8") as handle:
            self.assertEqual(handle.read().split(), ["aaa", "bbb", "ccc"])

    def test_a_job_that_wrote_its_exit_code_frees_its_slot_at_once(self):
        # A finished job is an orphan, and a zombie that `kill -0` still finds
        # until init reaps it: each one held its slot a second or two, three
        # in a row overran this file's ten-second wait on Windows, and a
        # container whose init never reaps would have held the slot for ever.
        # A live process whose job has written its status stands in for one.
        lingering = subprocess.run(
            [BASH, "-c", "sleep 30 >/dev/null 2>&1 < /dev/null & echo $!"],
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()
        self.addCleanup(subprocess.run, [BASH, "-c", f"kill {lingering}"], timeout=10)
        first = self.enqueue("aaa", "exit 0")
        os.replace(os.path.join(self.dir, "queue", first), os.path.join(self.dir, "running", first))
        with open(os.path.join(self.dir, "pids", first), "w", encoding="utf-8") as handle:
            handle.write(f"{lingering}\n")
        with open(os.path.join(self.dir, "status", first), "w", encoding="utf-8") as handle:
            handle.write("0\n")
        self.enqueue("bbb", f"touch {self.marker('ran')}")
        self.set_limit(SLOTS_NAME, 1)

        self.start_runner()

        self.wait_for(lambda: os.path.exists(self.marker("ran")), what="bbb to get the slot")
        self.assertEqual(self.listing()["aaa"], "done")
        still_there = subprocess.run([BASH, "-c", f"kill -0 {lingering}"], timeout=10)
        self.assertEqual(still_there.returncode, 0, "the stand-in process ended early")

    def test_a_forced_start_swapping_its_pid_is_not_taken_for_a_finished_job(self):
        # A forced start holds the entry with its own shell's pid, swaps the
        # job's in and exits. When that fell between the reaper's read and its
        # `kill -0`, the job was moved to done/ before bash had opened its
        # script, and never ran. `cat` is where the swap is made to happen.
        script = build_runner_script(self.dir)
        reap = script[script.index("reap() {") : script.index("# True when everything $1")]
        entry = "job_0001_aaa.sh"
        with open(os.path.join(self.dir, "running", entry), "w", encoding="utf-8") as handle:
            handle.write("exit 0\n")
        program = f"""
cd "{self.dir}" || exit 1
gone=$("$BASH" -c 'echo $$')
sleep 20 > /dev/null 2>&1 < /dev/null &
job=$!
echo "$gone" > "pids/{entry}"
cat() {{ command cat "$@"; echo "$job" > "pids/{entry}"; }}
{reap}
reap
echo "running:$(ls running) pid:$([ "$(command cat "pids/{entry}")" = "$job" ] && echo kept)"
# The job itself then ends without an exit code: that one is over.
kill "$job"; wait "$job" 2>/dev/null
reap
echo "after:$(ls running)"
"""
        done = subprocess.run([BASH, "-c", program], capture_output=True, text=True, timeout=30)
        self.assertEqual(
            done.stdout.split(), [f"running:{entry}", "pid:kept", "after:"], done.stderr
        )

    def test_it_exits_once_the_queue_empties(self):
        self.enqueue("aaa", "exit 0")

        process = self.start_runner()

        self.wait_for(lambda: process.poll() is not None, what="the runner to exit")
        self.assertFalse(os.path.isdir(os.path.join(self.dir, "lock")))


@needs_bash
class TestTheLimits(RunnerHarness):
    def test_the_slot_limit_is_respected(self):
        for name in ("aaa", "bbb", "ccc"):
            self.enqueue(name, f"echo x >> {self.marker('live')}; sleep {BUSY}")
        self.set_limit(SLOTS_NAME, 2)
        # This checks slots, so machine probing must not consume its deadline.
        self.set_limit(CORES_NAME, 4)
        self.set_limit(MEMORY_NAME, 0)

        self.start_runner()

        self.wait_for(
            lambda: sum(1 for v in self.listing().values() if v == "running") == 2,
            what="two jobs to be running",
        )
        # And never a third while those two are still going.
        time.sleep(BUSY / 3)
        self.assertLessEqual(sum(1 for v in self.listing().values() if v == "running"), 2)

    def test_cores_are_counted_not_just_jobs(self):
        # Four cores, two jobs wanting three each: they cannot overlap even
        # though the slot limit would allow it.
        self.enqueue("aaa", f"sleep {BUSY}", cores=3)
        self.enqueue("bbb", f"sleep {BUSY}", cores=3)
        self.set_limit(SLOTS_NAME, 8)
        self.set_limit(CORES_NAME, 4)

        self.start_runner()

        self.wait_for(lambda: self.listing().get("aaa") == "running", what="the first job")
        time.sleep(BUSY / 3)
        self.assertNotEqual(self.listing().get("bbb"), "running")

    def test_small_jobs_fit_alongside_each_other(self):
        self.enqueue("aaa", f"sleep {BUSY}", cores=2)
        self.enqueue("bbb", f"sleep {BUSY}", cores=2)
        self.set_limit(SLOTS_NAME, 8)
        self.set_limit(CORES_NAME, 4)

        self.start_runner()

        self.wait_for(
            lambda: sum(1 for v in self.listing().values() if v == "running") == 2,
            what="both jobs to run at once",
        )

    def test_a_job_larger_than_the_machine_still_runs(self):
        # Asking for more cores than exist must not mean waiting for ever.
        entry = self.enqueue("aaa", "exit 0", cores=99)
        self.set_limit(CORES_NAME, 4)

        self.start_runner()

        self.wait_for(lambda: self.status(entry) == "0", what="the oversized job")


@needs_bash
class TestTheDefaultHostProfileRunsInParallel(RunnerHarness):
    """What an untouched host profile actually does on a real runner.

    "Run at most" defaults to *no limit* and "Cores available" to *detect*.
    Sending the helper 1 for "no limit" made that combination strictly serial,
    which is the opposite of what runner mode is for -- and the peak below was
    1 before the fix.
    """

    def peak_concurrency(self, count: int, cores_each: int = 1, budget: int = 8) -> int:
        from job_manager.models import MODE_RUNNER, SCHEDULER_SHELL, HostProfile
        from job_manager.remote_runner import slots_for

        host = HostProfile(
            id="h",
            scheduler=SCHEDULER_SHELL,
            concurrency_mode=MODE_RUNNER,
            max_concurrent=0,
            runner_cores=0,
        )
        self.set_limit(SLOTS_NAME, slots_for(host))
        self.set_limit(CORES_NAME, budget)
        for index in range(count):
            self.enqueue(f"p{index}", f"sleep {BUSY}", cores=cores_each)

        self.start_runner()
        peak = 0
        deadline = time.time() + 40
        while time.time() < deadline:
            where = self.listing()
            peak = max(peak, sum(1 for state in where.values() if state == "running"))
            if where and all(state == "done" for state in where.values()):
                break
            time.sleep(0.05)
        return peak

    def test_single_core_jobs_run_together_up_to_the_core_budget(self):
        self.assertEqual(self.peak_concurrency(4, cores_each=1, budget=8), 4)

    def test_the_core_budget_is_what_stops_them(self):
        # Four jobs of four cores on an eight-core budget: two at a time.
        self.assertEqual(self.peak_concurrency(4, cores_each=4, budget=8), 2)


class TestDependencies(RunnerHarness):
    def test_a_dependent_job_waits_for_its_predecessor(self):
        self.enqueue("aaa", f"sleep {BUSY / 2}; echo aaa >> {self.marker('order')}")
        self.enqueue("bbb", f"echo bbb >> {self.marker('order')}", after="aaa")
        self.set_limit(SLOTS_NAME, 4)
        # Dependency ordering is independent of the CI machine's resources.
        self.set_limit(CORES_NAME, 4)
        self.set_limit(MEMORY_NAME, 0)

        self.start_runner()

        self.wait_for(lambda: self.listing().get("bbb") == "done", what="the dependent job")
        with open(self.marker("order"), encoding="utf-8") as handle:
            self.assertEqual(handle.read().split(), ["aaa", "bbb"])

    def test_a_failed_predecessor_blocks_the_job_behind_it(self):
        self.enqueue("aaa", "exit 1")
        entry = self.enqueue("bbb", f"touch {self.marker('ran')}", after="aaa")

        self.start_runner()

        self.wait_for(lambda: self.status(entry) == STATUS_BLOCKED, what="bbb to be blocked")
        self.assertFalse(os.path.exists(self.marker("ran")))

    def test_a_failed_predecessor_releases_it_when_success_is_not_required(self):
        self.enqueue("aaa", "exit 1")
        self.enqueue("bbb", f"touch {self.marker('ran')}", after="aaa", require_success=False)

        self.start_runner()

        self.wait_for(lambda: os.path.exists(self.marker("ran")), what="bbb to run")

    def test_waiting_on_a_job_that_was_never_queued_does_not_hang_the_runner(self):
        # The runner exits when the queue empties, so a job waiting for
        # something that will never arrive would otherwise keep it alive for
        # ever -- and never run either.
        entry = self.enqueue("bbb", "exit 0", after="nosuchjob")

        process = self.start_runner()

        self.wait_for(lambda: self.status(entry) == STATUS_BLOCKED, what="bbb blocked")
        self.wait_for(lambda: process.poll() is not None, what="the runner to exit")


@needs_bash
class TestReleasingADependent(RunnerHarness):
    """Cancel one job of a chain and keep the ones behind it."""

    def output(self, command: str) -> str:
        command = command.replace(self.tmp, bash_path(self.tmp))
        result = subprocess.run([BASH, "-lc", command], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_a_release_marks_the_job_and_leaves_its_script_alone(self):
        # Rewriting the queued script raced the runner's claim: a claim between
        # the read and the write left the job running *and* back in queue/.
        first = self.enqueue("aaa", "exit 0")
        second = self.enqueue("bbb", f"touch {self.marker('ran')}", after="aaa")
        queued = os.path.join(self.dir, "queue", second)
        with open(queued, "rb") as handle:
            original = handle.read()

        self.assertEqual(self.output(release_command(self.dir, second)), "released")
        self.assertEqual(self.output(cancel_command(self.dir, first)), "dequeued")

        with open(queued, "rb") as handle:
            self.assertEqual(handle.read(), original)
        self.assertTrue(os.path.exists(os.path.join(self.dir, "after_any", second)))
        self.start_runner()
        self.wait_for(lambda: self.status(second) == "0", what="the released job to run")

    def test_a_live_older_helper_still_has_the_header_rewritten(self):
        # It predates the marker and reads only the header.
        self.enqueue("aaa", "exit 0")
        second = self.enqueue("bbb", "exit 0", after="aaa")
        os.makedirs(os.path.join(self.dir, "lock"), exist_ok=True)
        lock_pid = bash_path(os.path.join(self.dir, "lock", "pid"))

        self.output(f"echo $$ > {shlex.quote(lock_pid)}; " + release_command(self.dir, second))

        with open(os.path.join(self.dir, "queue", second), encoding="utf-8") as handle:
            self.assertIn("# moleditpy-require-success: 0", handle.read())

    def test_a_job_no_longer_waiting_is_not_reported_released(self):
        entry = self.enqueue("aaa", "exit 0")
        os.replace(os.path.join(self.dir, "queue", entry), os.path.join(self.dir, "running", entry))

        self.assertEqual(self.output(release_command(self.dir, entry)), "")
        self.assertFalse(os.path.exists(os.path.join(self.dir, "after_any", entry)))


@needs_bash
class TestTheLock(RunnerHarness):
    """What the plugin's ensure step makes of a lock it finds."""

    def ensure(self) -> str:
        command = ensure_runner_command(self.dir, RUNNER_SCRIPT_NAME)
        command = command.replace(self.tmp, bash_path(self.tmp))
        result = subprocess.run([BASH, "-lc", command], capture_output=True, text=True, timeout=30)
        if "started" in result.stdout:
            lock = os.path.join(self.dir, "lock")
            self.addCleanup(self._wait_for_exit, lock)
        return result.stdout.strip()

    @staticmethod
    def _wait_for_exit(lock):
        # The queue is empty, so the helper started leaves at once.
        deadline = time.time() + 30
        while os.path.isdir(lock) and time.time() < deadline:
            time.sleep(0.05)

    def lock(self, **files) -> str:
        lock = os.path.join(self.dir, "lock")
        os.makedirs(lock, exist_ok=True)
        for name, text in files.items():
            with open(os.path.join(lock, name), "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text + "\n")
        return lock

    def age(self, lock: str, minutes: float) -> None:
        then = time.time() - minutes * 60
        for name in os.listdir(lock) + [""]:
            os.utime(os.path.join(lock, name), (then, then))

    def test_a_lock_still_waiting_for_its_pid_is_left_alone(self):
        # The moment between mkdir and the pid being written: a second ensure
        # here took the lock for a dead one and started a second helper.
        self.lock()

        self.assertEqual(self.ensure(), "running")

    def test_a_lock_that_never_got_a_pid_is_reclaimed_in_the_end(self):
        self.age(self.lock(), 5)

        self.assertEqual(self.ensure(), "started")

    def test_a_dead_pid_on_this_machine_is_reclaimed(self):
        self.lock(pid="999999999")

        self.assertEqual(self.ensure(), "started")

    def test_a_helper_on_another_login_node_is_not_judged_by_this_process_table(self):
        self.lock(pid="999999999", host="othernode", beat="999999999")

        self.assertEqual(self.ensure(), "running")

    def test_a_helper_on_another_node_that_stopped_beating_is_reclaimed(self):
        self.age(self.lock(pid="999999999", host="othernode", beat="999999999"), 30)

        self.assertEqual(self.ensure(), "started")

    def test_the_lock_names_this_machine(self):
        self.enqueue("aaa", f"sleep {BUSY}")
        self.assertEqual(self.ensure(), "started")
        name = subprocess.run(
            [BASH, "-c", "hostname 2>/dev/null || uname -n"], capture_output=True, text=True
        ).stdout.strip()

        with open(os.path.join(self.dir, "lock", "host"), encoding="utf-8") as handle:
            self.assertEqual(handle.read().strip(), name)


@needs_bash
class TestPause(RunnerHarness):
    def test_pausing_holds_the_queue(self):
        open(os.path.join(self.dir, PAUSED_NAME), "w").close()
        self.enqueue("aaa", f"touch {self.marker('ran')}")

        self.start_runner()

        time.sleep(BUSY)
        self.assertFalse(os.path.exists(self.marker("ran")))
        self.assertEqual(self.listing().get("aaa"), "queue")

    def test_resuming_lets_it_move_again(self):
        paused = os.path.join(self.dir, PAUSED_NAME)
        open(paused, "w").close()
        self.enqueue("aaa", f"touch {self.marker('ran')}")
        self.start_runner()
        time.sleep(BUSY)

        os.remove(paused)

        self.wait_for(lambda: os.path.exists(self.marker("ran")), what="the job to run")

    def run_command(self, command: str) -> int:
        """Run one of the plugin's own commands, as the transport would."""
        command = command.replace(self.tmp, bash_path(self.tmp))
        return subprocess.run([BASH, "-lc", command], timeout=10).returncode

    def test_the_plugins_own_pause_command_holds_the_queue(self):
        # The tests above make the flag by hand, which proves the runner reads
        # it and nothing about whether pause_command writes it. That command is
        # what the checkbox now sends, and it is a shell string, not a file op.
        self.enqueue("aaa", f"touch {self.marker('ran')}")

        self.assertEqual(self.run_command(pause_command(self.dir, True)), 0)
        self.start_runner()

        time.sleep(BUSY)
        self.assertFalse(os.path.exists(self.marker("ran")))
        self.assertEqual(self.listing().get("aaa"), "queue")

    def test_the_plugins_own_resume_command_releases_it(self):
        self.enqueue("aaa", f"touch {self.marker('ran')}")
        self.run_command(pause_command(self.dir, True))
        self.start_runner()
        time.sleep(BUSY)

        self.assertEqual(self.run_command(pause_command(self.dir, False)), 0)

        self.wait_for(lambda: os.path.exists(self.marker("ran")), what="the job to run")

    def test_the_state_the_plugin_reads_back_matches_reality(self):
        # queue_paused() parses this command's output; if the two disagree the
        # checkbox shows the opposite of what the host is doing.
        self.run_command(pause_command(self.dir, True))
        held = subprocess.run(
            [BASH, "-lc", is_paused_command(self.dir).replace(self.tmp, bash_path(self.tmp))],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.run_command(pause_command(self.dir, False))
        moving = subprocess.run(
            [BASH, "-lc", is_paused_command(self.dir).replace(self.tmp, bash_path(self.tmp))],
            capture_output=True,
            text=True,
            timeout=10,
        )

        self.assertEqual(held.stdout.strip(), PAUSED_NAME)
        self.assertEqual(moving.stdout.strip(), "running")

    def test_pausing_a_host_that_has_never_run_a_queue_works(self):
        # The controls are reachable before the first submission, so the flag
        # has to be settable on a directory that does not exist yet.
        fresh = os.path.join(self.tmp, "never_used")

        self.run_command(prepare_command(fresh))
        self.assertEqual(self.run_command(pause_command(fresh, True)), 0)

        self.assertTrue(os.path.exists(os.path.join(fresh, PAUSED_NAME)))

    def test_pausing_does_not_kill_a_running_job(self):
        self.enqueue("aaa", f"sleep {BUSY}; touch {self.marker('finished')}")
        self.start_runner()
        self.wait_for(lambda: self.listing().get("aaa") == "running", what="aaa running")

        open(os.path.join(self.dir, PAUSED_NAME), "w").close()

        self.wait_for(lambda: os.path.exists(self.marker("finished")), what="aaa to finish anyway")


@needs_bash
class TestTheShutdownRace(RunnerHarness):
    """The one race that makes "exit when empty" safe or unsafe."""

    def test_a_job_queued_as_the_runner_exits_is_not_dropped(self):
        # bbb lands in queue/ at the one moment that matters: after the runner
        # has seen an empty queue, before its lock is gone. An exported rm
        # does the move as the runner calls "rm -rf lock", so the same runner
        # must notice bbb on its second look, with no restart to cover for it.
        self.enqueue("aaa", "exit 0")
        entry = self.enqueue("bbb", f"touch {self.marker('ran')}", staged=True)
        staged = os.path.join(self.dir, "tmp", entry)
        env = dict(os.environ)
        env["BASH_FUNC_rm%%"] = (
            '() { if [ "$1" = -rf ] && [ "$2" = lock ] && [ -f tmp/' + entry + " ]; "
            "then mv tmp/" + entry + " queue/" + entry + '; fi; command rm "$@"; }'
        )
        process = self.start_runner(env=env)

        self.wait_for(
            lambda: not os.path.exists(staged) or process.poll() is not None,
            what="the runner to release its lock",
        )
        if os.path.exists(staged):
            self.skipTest("this bash does not import exported functions")
        self.wait_for(lambda: self.status(entry) == "0", what="bbb to run")
        self.assertTrue(os.path.exists(self.marker("ran")))

    def test_the_lock_is_released_on_exit(self):
        self.enqueue("aaa", "exit 0")
        process = self.start_runner()

        self.wait_for(lambda: process.poll() is not None, what="the runner to exit")

        self.assertFalse(os.path.isdir(os.path.join(self.dir, "lock")))


class TestEntryNames(unittest.TestCase):
    """Pure naming rules; no shell needed."""

    def test_numbers_are_padded_so_that_sorting_is_the_run_order(self):
        names = [entry_name(n, "abc") for n in (2, 10, 1)]

        self.assertEqual(
            sorted(names), [entry_name(1, "abc"), entry_name(2, "abc"), entry_name(10, "abc")]
        )

    def test_an_entry_round_trips(self):
        self.assertEqual(parse_entry(entry_name(7, "a1b2")), (7, "a1b2"))

    def test_an_unrecognised_name_is_ignored(self):
        self.assertEqual(parse_entry("notes.txt"), (0, ""))

    def test_the_next_number_follows_the_highest_used_anywhere(self):
        # Including finished jobs: reusing a number would put a new job ahead
        # of everything already waiting.
        existing = [entry_name(1, "a"), entry_name(9, "b"), entry_name(3, "c")]

        self.assertEqual(next_sequence(existing), 10)

    def test_an_empty_queue_starts_at_one(self):
        self.assertEqual(next_sequence([]), 1)

    def test_a_listing_maps_job_ids_to_where_they_are(self):
        stdout = f"queue {entry_name(2, 'bbb')}\nrunning {entry_name(1, 'aaa')}\nnonsense\n"

        self.assertEqual(parse_listing(stdout), {"bbb": "queue", "aaa": "running"})


@needs_bash
class TestTheTeardownKillsWhatBashRecorded(unittest.TestCase):
    """The harness's own teardown, which once killed the wrong process."""

    def test_a_pid_written_by_bash_is_killed_through_bash(self):
        # What the runner records: $! of a job that then execs. Under Git Bash
        # that is an MSYS pid, which os.kill would read as a Windows one.
        tmp = tempfile.mkdtemp(prefix="teardown_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        pids = os.path.join(tmp, "pids")
        os.makedirs(pids)
        record = bash_path(os.path.join(pids, "aaa"))
        job = subprocess.Popen(
            [BASH, "-c", f"echo $$ > '{record}'; exec sleep 30"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(job.wait, 10)
        self.addCleanup(job.kill)
        written = os.path.join(pids, "aaa")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if os.path.exists(written) and os.path.getsize(written):
                break
            time.sleep(0.05)

        self.assertEqual(kill_dispatched_jobs(tmp, shell=BASH), 1)
        self.assertIsNotNone(job.wait(timeout=10))


if __name__ == "__main__":
    unittest.main()
