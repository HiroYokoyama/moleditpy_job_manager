"""Reading a host's load and memory out of one command's output.

The parser is deliberately forgiving: a login banner, a warning from a dotfile
or a source that simply is not there must cost the fields that *were* answered.
"""

import subprocess
import shutil
import unittest

import pytest

from job_manager import host_stats

from .bash_support import find_bash

BASH = find_bash()


class TestParsing(unittest.TestCase):
    def test_a_complete_answer(self):
        stats = host_stats.parse("cores=8\nload=1.60 1.20 0.90\nmem_total=64000\nmem_free=16000\n")
        self.assertEqual(stats.cores, 8)
        self.assertEqual(stats.load, (1.60, 1.20, 0.90))
        self.assertEqual(stats.mem_total_mb, 64000)
        self.assertEqual(stats.mem_used_mb, 48000)
        self.assertTrue(stats.ok)

    def test_load_against_the_thread_count(self):
        # A load equal to the thread count is a full machine, which is where
        # the bar should be full -- not at some arbitrary 100. No threads=
        # line here, so it falls back to the core count.
        stats = host_stats.parse("cores=8\nload=8.0 8.0 8.0\n")
        self.assertEqual(stats.load_fraction, 1.0)
        self.assertEqual(host_stats.parse("cores=8\nload=2.0 2 2").load_fraction, 0.25)

    def test_an_overloaded_machine_stays_at_full(self):
        stats = host_stats.parse("cores=4\nload=99.0 99.0 99.0\n")
        self.assertEqual(stats.load_fraction, 1.0)
        self.assertIn("99.00", stats.summary)

    def test_memory_the_host_did_not_report(self):
        # macOS and some containers have no MemAvailable. Reporting "0.0 GB
        # used" would be inventing a number.
        stats = host_stats.parse("cores=4\nmem_total=16000\n")
        self.assertEqual(stats.mem_used_mb, 0)
        self.assertEqual(stats.memory_fraction, 0.0)
        self.assertIn("total", stats.summary)

    def test_noise_around_the_answer_is_ignored(self):
        stats = host_stats.parse(
            "Welcome to the cluster!\n"
            "bash: /etc/profile.d/broken.sh: line 3: warning\n"
            "cores=2\n"
            "\n"
            "load=0.10 0.20 0.30\n"
        )
        self.assertEqual(stats.cores, 2)
        self.assertEqual(stats.load[0], 0.10)

    def test_nothing_at_all(self):
        stats = host_stats.parse("")
        self.assertEqual(stats.cores, 0)
        self.assertEqual(stats.load, ())
        self.assertEqual(stats.load_fraction, 0.0)
        self.assertEqual(stats.summary, "no answer")

    def test_rubbish_values_do_not_raise(self):
        stats = host_stats.parse("cores=lots\nload=high\nmem_total=plenty\n")
        self.assertEqual(stats.cores, 0)
        self.assertEqual(stats.load, ())

    def test_an_error_is_what_the_summary_says(self):
        stats = host_stats.HostStats(error="ssh: connect: timed out")
        self.assertFalse(stats.ok)
        self.assertEqual(stats.summary, "ssh: connect: timed out")

    def test_the_windows_command_is_powershell(self):
        self.assertIn("Get-CimInstance", host_stats.command_for(True))
        self.assertNotIn("Get-CimInstance", host_stats.command_for(False))


@unittest.skipUnless(BASH, "needs a bash")
class TestTheProbeRunsForReal(unittest.TestCase):
    """The command is shell, so text assertions about it prove very little."""

    def run_probe(self) -> str:
        result = subprocess.run(
            [BASH, "-c", host_stats.POSIX_COMMAND],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_it_answers_with_parseable_lines(self):
        stats = host_stats.parse(self.run_probe())
        # Cores is the one field every Unix answers, one way or another.
        self.assertGreaterEqual(stats.cores, 1)

    def test_it_says_nothing_on_stderr_about_missing_sources(self):
        # /proc, sysctl and uptime are each guarded; a host without one of them
        # must not fill the log with errors every two seconds.
        result = subprocess.run(
            [BASH, "-c", host_stats.POSIX_COMMAND],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.stderr.strip(), "")

    def test_the_uptime_fallback_parses_both_flavours(self):
        # The path taken where there is no /proc/loadavg. Fed fixed output
        # rather than this machine's: Git Bash's uptime prints no load at all,
        # so testing the local one would measure the machine, not the pipeline.
        pipeline = "sed -n 's/.*load averages*:[ ]*//p' | tr -d ','"
        samples = {
            "linux": " 15:12:32 up 19:51,  1 user,  load average: 0.35, 0.44, 0.51",
            "macos": "15:12  up 3 days,  2:11, 3 users, load averages: 1.20 1.10 1.05",
        }
        for flavour, line in samples.items():
            result = subprocess.run(
                [BASH, "-c", f"echo loadavg=$(echo {line!r} | {pipeline})"],
                capture_output=True,
                text=True,
                timeout=60,
            )
            stats = host_stats.parse(result.stdout)
            self.assertEqual(len(stats.loadavg), 3, f"{flavour}: {result.stdout!r}")
            self.assertGreater(stats.loadavg[0], 0, flavour)

    def test_a_fake_nvidia_smi_on_path_is_read(self):
        # The real query string, through the real sed, from a stand-in
        # nvidia-smi: the padding nvidia-smi puts after each comma included.
        import os
        import tempfile

        with tempfile.TemporaryDirectory() as folder:
            fake = os.path.join(folder, "nvidia-smi")
            with open(fake, "w", newline="\n") as handle:
                handle.write(
                    '#!/bin/sh\ncase "$*" in *--query-gpu=index,utilization.gpu*) '
                    'printf "0, 40, 1024, 8192\\n1, [N/A], 0, 16384\\n";; esac\n'
                )
            os.chmod(fake, 0o755)
            unix = folder.replace("\\", "/")
            if len(unix) > 1 and unix[1] == ":":
                unix = "/" + unix[0].lower() + unix[2:]
            result = subprocess.run(
                [BASH, "-c", f'PATH="{unix}:$PATH"; ' + host_stats.POSIX_COMMAND],
                capture_output=True,
                text=True,
                timeout=60,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        stats = host_stats.parse(result.stdout)
        self.assertEqual(stats.gpu_usage, ((40.0, 1024, 8192), (None, 0, 16384)))
        self.assertAlmostEqual(stats.gpu_fraction, 0.4)


class TestGpus(unittest.TestCase):
    def test_gpu_lines_are_read_and_junk_is_skipped(self):
        stats = host_stats.parse("cores=4\ngpu=0,45,1000,8000\ngpu=1,[N/A],10,16000\ngpu=junk\n")
        self.assertEqual(stats.gpu_usage, ((45.0, 1000, 8000), (None, 10, 16000)))
        # The mean of the GPUs that report a figure.
        self.assertAlmostEqual(stats.gpu_fraction, 0.45)
        self.assertIn("GPU 45% (2 GPUs)", stats.summary)

    def test_no_gpu_means_no_reading(self):
        stats = host_stats.parse("cores=4\n")
        self.assertEqual(stats.gpu_usage, ())
        self.assertIsNone(stats.gpu_fraction)
        self.assertNotIn("GPU", stats.summary)

    def test_a_job_server_reports_its_gpus_and_budget(self):
        stats = host_stats.from_server(
            {
                "gpu_usage": [
                    {"utilization_percent": 30, "memory_used_mb": 5, "memory_total_mb": 10},
                    {"utilization_percent": None, "memory_used_mb": 1, "memory_total_mb": 10},
                    "junk",
                ],
                "gpus": 2,
                "reserved_gpus": 1,
            }
        )
        self.assertEqual(stats.gpu_usage, ((30, 5, 10), (None, 1, 10)))
        self.assertEqual((stats.budget_gpus, stats.reserved_gpus), (2, 1))
        self.assertEqual(host_stats.from_server({"gpu_usage": "x"}).gpu_usage, ())

    def test_both_probes_ask_nvidia_smi_the_same_question(self):
        self.assertIn(host_stats.GPU_QUERY, host_stats.POSIX_COMMAND)
        self.assertIn(host_stats.GPU_QUERY, host_stats.POWERSHELL_COMMAND)
        self.assertIn("/usr/lib/wsl/lib/nvidia-smi", host_stats.POSIX_COMMAND)
        self.assertIn("NVSMI\\nvidia-smi.exe", host_stats.POWERSHELL_COMMAND)


if __name__ == "__main__":
    unittest.main()


class TestCoresAreNotThreads(unittest.TestCase):
    """`nproc` counts logical processors, which is not what a core is."""

    def test_both_are_reported(self):
        stats = host_stats.parse("cores=8\nthreads=16\nload=8.0 8.0 8.0\n")
        self.assertEqual(stats.cores, 8)
        self.assertEqual(stats.threads, 16)

    def test_the_bar_is_scaled_to_threads(self):
        # A load of 8 on a 16-thread machine is half its thread usability --
        # the meter reads thread usability, not physical core saturation.
        stats = host_stats.parse("cores=8\nthreads=16\nload=8.0 8.0 8.0\n")
        self.assertEqual(stats.load_fraction, 0.5)

    def test_the_bar_falls_back_to_cores_with_no_thread_count(self):
        # macOS's sysctl branch does not report threads.
        stats = host_stats.parse("cores=8\nload=8.0 8.0 8.0\n")
        self.assertEqual(stats.load_fraction, 1.0)

    def test_the_summary_names_threads_separately(self):
        stats = host_stats.parse("cores=6\nthreads=12\nload=1.0 1.0 1.0\n")
        self.assertIn("6 cores", stats.summary)
        self.assertIn("12 threads", stats.summary)

    def test_a_machine_without_hyperthreading_says_cores_only(self):
        stats = host_stats.parse("cores=4\nthreads=4\nload=1.0 1.0 1.0\n")
        self.assertIn("4 cores", stats.summary)
        self.assertNotIn("threads", stats.summary)

    def test_the_probe_asks_for_physical_cores(self):
        # The same detection the helper queue uses, not a bare nproc.
        self.assertIn("lscpu", host_stats.POSIX_COMMAND)
        self.assertIn("hw.physicalcpu", host_stats.POSIX_COMMAND)

    @unittest.skipUnless(BASH, "needs a bash")
    def test_the_real_probe_separates_them(self):
        result = subprocess.run(
            [BASH, "-c", host_stats.POSIX_COMMAND], capture_output=True, text=True, timeout=60
        )
        stats = host_stats.parse(result.stdout)
        self.assertGreaterEqual(stats.cores, 1)
        self.assertGreaterEqual(stats.threads, stats.cores)


class TestInstantaneousCPUStatParsing(unittest.TestCase):
    """Real-time CPU parsing and summary formatting."""

    def test_posix_command_samples_proc_stat(self):
        self.assertIn("/proc/stat", host_stats.POSIX_COMMAND)
        self.assertIn("sleep", host_stats.POSIX_COMMAND)

    @unittest.skipUnless(shutil.which("awk"), "awk is not installed")
    def test_cpu_sums_stay_integers_past_2_pow_31(self):
        # mawk prints a bare 2159720000 as 2.15972e+09, which bash's $(( ))
        # cannot read; the awk program must print every sum as a plain integer.
        line = "cpu  2000000000 100 100000000 50000000 10 20 30 0 0 0\n"
        result = subprocess.run(
            ["awk", host_stats.CPU_SUMS_AWK.strip("'")],
            input=line,
            capture_output=True,
            text=True,
            timeout=20,
        )
        busy, total = result.stdout.split()
        self.assertEqual(busy, "2100000150")
        self.assertEqual(total, "2150000160")

    def test_summary_reports_cpu_label(self):
        stats = host_stats.parse("cores=4\nload=2.50 1.00 0.50\nmem_total=16000\nmem_free=8000\n")
        self.assertIn("CPU 2.50 1.00 0.50", stats.summary)

    def test_instant_cpu_fraction_computation(self):
        stats = host_stats.parse("cores=4\nload=3.60 1.20 0.80\n")
        self.assertEqual(stats.load[0], 3.60)
        self.assertAlmostEqual(stats.load_fraction, 0.90)


class TestTheThreeLoadAverages(unittest.TestCase):
    """The 1, 5 and 15 minute averages, kept apart from the CPU meter's reading."""

    SAMPLE = "cores=4\nload=3.60\nloadavg=0.35 0.44 0.51\n"

    def test_all_three_are_read(self):
        stats = host_stats.parse(self.SAMPLE)
        self.assertEqual(stats.loadavg, (0.35, 0.44, 0.51))
        # The meter still draws the instantaneous reading, not the average.
        self.assertEqual(stats.load, (3.60,))

    def test_the_summary_says_both(self):
        stats = host_stats.parse(self.SAMPLE)
        self.assertIn("CPU 3.60", stats.summary)
        self.assertIn("load avg 0.35 0.44 0.51", stats.summary)

    def test_a_host_with_no_instant_reading_falls_back_to_the_average(self):
        # No /proc/stat, so no load= line at all: the meter would read zero on
        # a busy machine if it did not borrow the 1-minute average.
        stats = host_stats.parse("cores=4\nloadavg=2.00 1.00 0.50\n")
        self.assertEqual(stats.load, (2.00,))
        self.assertAlmostEqual(stats.load_fraction, 0.5)

    def test_windows_reports_no_average(self):
        # Windows keeps no run-queue average, so the card shows none.
        stats = host_stats.parse("cores=4\nthreads=8\nload=4.00\n")
        self.assertEqual(stats.loadavg, ())
        self.assertNotIn("load avg", stats.summary)

    def test_the_instant_reading_is_no_longer_spliced_into_the_triple(self):
        # It used to print `load=$inst <5min> <15min>`, which made the first
        # of three "load averages" a number that was never one.
        self.assertNotIn("echo load=$inst $(cut", host_stats.POSIX_COMMAND)
        self.assertIn("echo loadavg=$(cut -d' ' -f1-3 /proc/loadavg)", host_stats.POSIX_COMMAND)

    @unittest.skipUnless(BASH, "needs a bash")
    def test_the_real_probe_answers_with_three(self):
        result = subprocess.run(
            [BASH, "-c", host_stats.POSIX_COMMAND], capture_output=True, text=True, timeout=60
        )
        stats = host_stats.parse(result.stdout)
        if stats.loadavg:  # Git Bash on Windows has neither source.
            self.assertEqual(len(stats.loadavg), 3, result.stdout)


class TestJobServerResources:
    """A Job Server's /system/resources answer, as the monitor draws it."""

    def test_whole_pc_reading_and_queue(self):
        from job_manager.host_stats import from_server

        stats = from_server(
            {
                "cpu_percent": 37.4,
                "memory_used_mb": 6144,
                "memory_total_mb": 16384,
                "running": 2,
                "pending": 5,
                "paused": False,
                "cpus": 8,
                "reserved_cpus": 6,
            }
        )
        assert stats.ok
        assert stats.load_fraction == pytest.approx(0.374)
        assert stats.mem_used_mb == 6144
        assert stats.queue_text == "2 running, 5 waiting"
        assert stats.summary == "CPU 37%, 6.0/16.0 GB, 2 running, 5 waiting"

    def test_paused_queue_and_an_older_server_without_whole_pc_readings(self):
        from job_manager.host_stats import from_server

        stats = from_server({"running": 0, "pending": 1, "paused": True})
        assert stats.cpu_percent is None and stats.load_fraction == 0.0
        assert stats.summary == "0 running, 1 waiting (queue paused)"

    def test_malformed_values_are_left_out_rather_than_guessed(self):
        from job_manager.host_stats import from_server

        stats = from_server(
            {
                "cpu_percent": None,
                "running": True,
                "pending": -1,
                "memory_total_mb": "lots",
                "memory_used_mb": 10,
            }
        )
        assert stats.cpu_percent is None and stats.mem_total_mb == 0
        assert stats.queue_text == ""
        assert not from_server(["not", "a", "dict"]).ok

    def test_fully_used_memory_still_reads_as_full(self):
        from job_manager.host_stats import from_server

        stats = from_server({"memory_used_mb": 8192, "memory_total_mb": 8192})
        assert stats.memory_fraction == pytest.approx(1.0, abs=1e-3)
