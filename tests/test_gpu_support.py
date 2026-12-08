"""NVIDIA GPUs as a third budget, reserved by count and pinned by device.

A GPU job that lands on a GPU another job already holds does not slow down
gracefully the way an overcommitted core does: it runs out of device memory
and dies. So the helper hands out devices, not just a count, and a queue
system is asked for them in its own directive.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
import unittest

from job_manager import remote_runner, remote_runner_ps
from job_manager.models import HostProfile, SubmitPreset
from job_manager.schedulers import get_scheduler

from .bash_support import find_bash

BASH = find_bash()


def _script(scheduler: str, **kwargs) -> str:
    preset = SubmitPreset(command_template="mycommand {input}", **kwargs)
    return get_scheduler(scheduler).build_script(
        "j", preset, "mol.inp", "job.log", remote_dir="/opt/jobs/x"
    )


class TestQueueSystemDirectives(unittest.TestCase):
    def test_slurm_asks_for_gres(self):
        self.assertIn("#SBATCH --gres=gpu:2", _script("slurm", gpus=2))

    def test_slurm_says_nothing_without_gpus(self):
        self.assertNotIn("--gres", _script("slurm"))

    def test_pbs_adds_ngpus_even_on_one_core(self):
        # ppn 1 used to skip the nodes line altogether, which would drop the GPUs.
        self.assertIn("#PBS -l nodes=1:ppn=1:ngpus=1", _script("pbs", gpus=1))

    def test_pbs_says_nothing_without_gpus(self):
        self.assertNotIn("ngpus", _script("pbs", cpus_per_task=4))


class TestTheHelperProtocol(unittest.TestCase):
    def entry(self, flavour, **kwargs):
        return flavour.build_job_script(
            "/opt/jobs/x", "run.sh", "job.log", entry="job_0001_a.sh", directory="/r", **kwargs
        )

    def test_both_flavours_record_zero_cores_and_default_to_one(self):
        for flavour in (remote_runner, remote_runner_ps):
            with self.subTest(flavour=flavour.__name__):
                self.assertIn(
                    f"{remote_runner.CORES_TAG} 0", self.entry(flavour, cores=0).splitlines()
                )
                self.assertIn(f"{remote_runner.CORES_TAG} 1", self.entry(flavour).splitlines())

    def test_both_flavours_read_zero_cores_as_none(self):
        bash = remote_runner.build_runner_script("/r")
        self.assertNotIn('positive "$(header "$1" \'# moleditpy-cores:\')" 1', bash)
        ps = remote_runner_ps.build_runner_script("C:\\r")
        self.assertIn("if ($v -match '^\\d+$') { return [int]$v }", ps)

    def test_the_queue_report_keeps_zero_cores(self):
        detail = remote_runner.parse_queue_detail(
            "entry queue job_0001_abc123.sh 0 1024 0 1\nentry running job_0002_def456.sh\n"
        )
        self.assertEqual(detail["waiting"][0]["cores"], 0)
        self.assertEqual(detail["running"][0]["cores"], 1)

    def test_requested_cores_honours_an_explicit_zero(self):
        from job_manager.schedulers.base import requested_cores

        self.assertEqual(requested_cores(SubmitPreset(cpus_per_task=0, ntasks=4)), 0)
        self.assertEqual(requested_cores(SubmitPreset(cpus_per_task=2, ntasks=3)), 6)
        self.assertEqual(requested_cores(SubmitPreset()), 1)

    def test_both_flavours_tag_the_request(self):
        for flavour in (remote_runner, remote_runner_ps):
            with self.subTest(flavour=flavour.__name__):
                self.assertIn(f"{remote_runner.GPUS_TAG} 2", self.entry(flavour, gpus=2))
                self.assertNotIn(remote_runner.GPUS_TAG, self.entry(flavour, gpus=0))

    def test_queue_detail_reads_gpus_and_devices(self):
        detail = remote_runner.parse_queue_detail(
            "limit gpus 2\n"
            "entry running job_0001_a.sh 1 0 0 2 0,1\n"
            "entry queue job_0002_b.sh 1 0 0 1\n"
            "entry queue job_0003_c.sh 1 0 0\n"
        )
        self.assertEqual(detail["limits"]["gpus"], 2)
        self.assertEqual(detail["running"][0]["gpus"], 2)
        self.assertEqual(detail["running"][0]["gpu_devices"], [0, 1])
        self.assertEqual(detail["waiting"][0]["gpus"], 1)
        self.assertEqual(detail["waiting"][0]["gpu_devices"], [])
        # A helper from before GPUs reports none.
        self.assertEqual(detail["waiting"][1]["gpus"], 0)

    def test_the_probe_reports_gpus(self):
        for flavour in (remote_runner, remote_runner_ps):
            with self.subTest(flavour=flavour.__name__):
                self.assertIn("gpus=", flavour.probe_command())
        self.assertEqual(remote_runner.parse_probe_gpus("cores=8 memory=1 gpus=4"), 4)
        self.assertEqual(remote_runner.parse_probe_gpus("cores=8 memory=1"), 0)
        self.assertEqual(remote_runner.parse_probe_gpus("gpus=junk"), 0)

    def test_the_budget_file(self):
        self.assertIn("rm -f", remote_runner.set_gpus_command("/r", None))
        # 0 is written: a budget of none, not "count them".
        self.assertIn("echo 0 >", remote_runner.set_gpus_command("/r", 0))
        self.assertIn("Remove-Item", remote_runner_ps.set_gpus_command(r"C:\r", None))
        self.assertIn("0", remote_runner_ps.set_gpus_command(r"C:\r", 0))

    def test_setup_carries_the_budget(self):
        self.assertIn(remote_runner.GPUS_NAME, remote_runner.setup_command("/r", 4, 16, 0, gpus=2))
        self.assertNotIn("&&", remote_runner_ps.setup_command(r"C:\r", 4, 16, 0, gpus=2))

    def test_gpus_for_a_host(self):
        self.assertIsNone(remote_runner.gpus_for(HostProfile(runner_detect=True)))
        self.assertEqual(remote_runner.gpus_for(HostProfile(runner_detect=True, runner_gpus=2)), 2)
        self.assertEqual(remote_runner.gpus_for(HostProfile(runner_detect=False)), 0)

    def test_both_flavours_pin_only_jobs_that_asked(self):
        bash = remote_runner.build_runner_script("/r")
        self.assertIn('if [ -n "$2" ]; then export CUDA_VISIBLE_DEVICES="$2"; fi', bash)
        ps = remote_runner_ps.build_runner_script(r"C:\r")
        self.assertIn("CUDA_VISIBLE_DEVICES", ps)


class TestSubmitRefusesWhatCannotFit(unittest.TestCase):
    def setUp(self):
        # The pytest-only CI job has no Qt, and the checks live on the dialog.
        try:
            import PySide6.QtWidgets  # noqa: F401
        except ImportError:
            self.skipTest("PySide6 is not installed")

    def overrun(self, host, gpus):
        from job_manager.submit_dialog import SubmitDialog

        return SubmitDialog._resource_overrun(
            host, SubmitPreset(command_template="x", cpus_per_task=1, gpus=gpus)
        )

    def test_a_typed_budget_of_none_refuses_a_gpu_job(self):
        host = HostProfile(scheduler="shell", runner_detect=False, runner_cores=4)
        self.assertTrue(host.uses_remote_runner)
        self.assertIn("GPU", self.overrun(host, 1))
        host.runner_gpus = 2
        self.assertEqual(self.overrun(host, 2), "")

    def test_the_server_budget(self):
        from job_manager.submit_dialog import SubmitDialog

        preset = SubmitPreset(command_template="x", cpus_per_task=1, memory="1G", gpus=2)
        resources = {"cpus": 8, "memory_mb": 8192, "gpus": 1}
        self.assertIn("GPU request 2", SubmitDialog._server_resource_overrun(resources, preset))
        resources["gpus"] = 2
        self.assertEqual(SubmitDialog._server_resource_overrun(resources, preset), "")


@unittest.skipUnless(BASH, "needs a bash")
class TestTheRunnerReallyHandsOutDevices(unittest.TestCase):
    """Real bash, real runner: which job sees which GPU."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gpu_runner_")
        self.addCleanup(self._cleanup)
        self.dir = os.path.join(self.tmp, "runner").replace("\\", "/")
        self.jobs = os.path.join(self.tmp, "jobs").replace("\\", "/")
        for name in remote_runner.SUBDIRS:
            os.makedirs(os.path.join(self.dir, name), exist_ok=True)
        os.makedirs(self.jobs, exist_ok=True)
        self.script = os.path.join(self.dir, remote_runner.RUNNER_SCRIPT_NAME)
        with open(self.script, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(remote_runner.build_runner_script(self.dir, poll_seconds=0.1))
        for name, value in (
            (remote_runner.SLOTS_NAME, remote_runner.UNLIMITED_SLOTS),
            (remote_runner.CORES_NAME, 64),
            (remote_runner.GPUS_NAME, 2),
        ):
            with open(os.path.join(self.dir, name), "w", encoding="utf-8", newline="\n") as handle:
                handle.write(f"{value}\n")
        self.processes = []

    def _cleanup(self):
        for process in self.processes:
            if process.poll() is None:
                process.kill()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def enqueue(self, job_id, seconds, gpus=0, cores=1):
        job_dir = os.path.join(self.jobs, job_id).replace("\\", "/")
        os.makedirs(job_dir, exist_ok=True)
        with open(os.path.join(job_dir, "run.sh"), "w", encoding="utf-8", newline="\n") as handle:
            handle.write(
                "#!/bin/bash\n"
                'echo "${CUDA_VISIBLE_DEVICES-unset}" > devices.txt\n'
                "date +%s%N > started.txt\n"
                f"sleep {seconds}\n"
                "date +%s%N > ended.txt\n"
            )
        existing = []
        for name in ("queue", "running", "done"):
            existing += os.listdir(os.path.join(self.dir, name))
        entry = remote_runner.entry_name(remote_runner.next_sequence(existing), job_id)
        script = remote_runner.build_job_script(
            job_dir,
            "run.sh",
            "job.log",
            entry=entry,
            directory=self.dir,
            job_name=job_id,
            cores=cores,
            gpus=gpus,
        )
        temp = os.path.join(self.dir, "tmp", entry)
        with open(temp, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(script)
        os.replace(temp, os.path.join(self.dir, "queue", entry))

    # Returns as soon as every job is done; the deadline only matters when Git
    # Bash, starting each process slowly under a parallel run, falls behind.
    def run_all(self, timeout=90.0):
        process = subprocess.Popen(
            [BASH, self.script], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        self.processes.append(process)
        peak = 0
        deadline = time.time() + timeout
        while time.time() < deadline:
            where = {}
            for name in ("queue", "running", "done"):
                for entry in os.listdir(os.path.join(self.dir, name)):
                    where[entry] = name
            peak = max(peak, sum(1 for state in where.values() if state == "running"))
            if where and all(state == "done" for state in where.values()):
                break
            time.sleep(0.05)
        return peak

    def stamp(self, job_id, name):
        with open(os.path.join(self.jobs, job_id, name), encoding="utf-8") as handle:
            return int(handle.read().strip())

    def devices(self, job_id):
        with open(os.path.join(self.jobs, job_id, "devices.txt"), encoding="utf-8") as handle:
            return handle.read().strip()

    def test_two_one_gpu_jobs_get_different_devices_and_a_third_waits(self):
        self.enqueue("a", 1.5, gpus=1)
        self.enqueue("b", 1.5, gpus=1)
        self.enqueue("c", 0.2, gpus=1)
        self.enqueue("plain", 0.2)

        peak = self.run_all()

        # a and b hold both GPUs; c waits for one (and, in queue order, plain behind it).
        self.assertLessEqual(peak, 3)
        first_free = min(self.stamp("a", "ended.txt"), self.stamp("b", "ended.txt"))
        self.assertGreaterEqual(self.stamp("c", "started.txt"), first_free)
        self.assertEqual({self.devices("a"), self.devices("b")}, {"0", "1"})
        self.assertIn(self.devices("c"), {"0", "1"})
        # A job that reserved nothing is not pinned to nothing.
        self.assertEqual(self.devices("plain"), "unset")

    def test_a_zero_core_gpu_job_starts_while_every_core_is_taken(self):
        # The shape of a CUDA job beside a CPU calculation holding the machine:
        # it used to count as one core and wait for the whole calculation.
        with open(os.path.join(self.dir, remote_runner.CORES_NAME), "w", newline="\n") as handle:
            handle.write("2\n")
        # Long enough that Git Bash's slow process start cannot outlast it.
        self.enqueue("busy", 6.0, cores=2)
        self.enqueue("gpu", 0.2, gpus=1, cores=0)
        self.enqueue("cpu", 0.2, cores=1)

        self.run_all()

        self.assertLess(self.stamp("gpu", "started.txt"), self.stamp("busy", "ended.txt"))
        self.assertEqual(self.devices("gpu"), "0")
        # A one-core job still waits for its core.
        self.assertGreaterEqual(self.stamp("cpu", "started.txt"), self.stamp("busy", "ended.txt"))

    def test_a_two_gpu_job_gets_both(self):
        self.enqueue("both", 0.2, gpus=2)
        self.run_all()
        self.assertEqual(self.devices("both"), "0,1")


if __name__ == "__main__":
    unittest.main()
