"""The record each job keeps beside its sentinel, and what it lets come back.

The job list on one machine used to be the only place that knew where a job
ran, under whom, with which settings and why. These tests hold the record
that now travels with the job directory: what is in it, that writing it never
costs a submission, that it comes along with every download, and that a job
list rebuilt from a folder or from a host gets the whole job back.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest

from job_manager import dialect, job_metadata, runner
from job_manager.folder_scan import scan_folder
from job_manager.job_metadata import (
    METADATA_NAME,
    SERVER_FORMAT,
    SERVER_METADATA_NAME,
    FolderIndex,
    build_record,
    history_entry,
    job_from_records,
    locate_job_folder,
    metadata_name_for,
    write_local_record,
)
from job_manager.models import SENTINEL_NAME, STATE_DONE, STATE_FAILED, STATE_SUBMITTED, Job
from job_manager.result_files import is_plugin_file

from .bash_support import BASH, bash_path
from .fakes import FakeTransport, make_host, make_job, make_preset


def write(path: str, text: str = "x\n") -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    return path


class TempCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="records_")
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def path(self, *parts: str) -> str:
        return os.path.join(self.root, *parts)


class TestTheRecord(unittest.TestCase):
    def test_it_carries_host_submitter_and_where_the_job_ran(self):
        job = make_job(
            remote_dir="~/moleditpy_jobs/20260101_opt_job1",
            remote_job_id="4823917",
            input_files=["/opt/work/mol.inp"],
            note="first try",
        )
        record = build_record(
            job,
            make_host(),
            plugin_version="9.9.9",
            execution={"absolute_dir": "/home/tester/moleditpy_jobs/x", "run_as": "tester"},
        )
        self.assertEqual(record["format"], job_metadata.FORMAT)
        self.assertEqual(record["job"]["remote_job_id"], "4823917")
        self.assertEqual(record["job"]["note"], "first try")
        self.assertEqual(record["host"]["hostname"], "login.example.org")
        self.assertEqual(record["host"]["username"], "tester")
        self.assertEqual(record["execution"]["remote_dir"], job.remote_dir)
        self.assertEqual(record["execution"]["absolute_dir"], "/home/tester/moleditpy_jobs/x")
        self.assertEqual(record["submitter"]["input_files"], ["/opt/work/mol.inp"])
        self.assertIn("user", record["submitter"])
        self.assertIn("machine", record["submitter"])
        self.assertEqual(record["writer"]["version"], "9.9.9")

    def test_no_credential_or_key_path_is_written(self):
        host = make_host(key_path="/opt/keys/id_secret", ssh_options=["IdentityFile=/opt/k"])
        text = job_metadata.dumps(build_record(make_job(remote_dir="/r"), host))
        self.assertNotIn("id_secret", text)
        self.assertNotIn("IdentityFile", text)

    def test_what_only_this_machine_knows_is_left_out(self):
        job = make_job(downloaded=True, downloaded_files=["/opt/here/mol.out"], number=7)
        record = build_record(job)
        for key in ("downloaded", "downloaded_files", "number"):
            self.assertNotIn(key, record["job"])

    def test_a_second_writer_extends_the_history_and_keeps_the_submitter(self):
        job = make_job(remote_dir="/r")
        first = build_record(job, history=[history_entry("submitted", note="")])
        first["submitter"]["machine"] = "first-machine"
        second = build_record(job, history=[history_entry("note", note="changed")], previous=first)
        self.assertEqual([e["event"] for e in second["history"]], ["submitted", "note"])
        self.assertEqual(second["submitter"]["machine"], "first-machine")

    def test_the_same_entry_is_not_kept_twice(self):
        entry = history_entry("finished", state="DONE")
        record = build_record(make_job(), history=[entry])
        again = build_record(make_job(), history=[entry], previous=record)
        self.assertEqual(len(again["history"]), 1)

    def test_a_cleared_note_is_still_recorded(self):
        self.assertEqual(history_entry("note", note="")["note"], "")

    def test_a_stable_record_is_identical_when_written_twice(self):
        # A Job Server refuses a retried submission whose manifest changed.
        job = make_job(note="n")
        once = job_metadata.dumps(
            build_record(job, history=[history_entry("submitted", stamped=False)], stable=True)
        )
        twice = job_metadata.dumps(
            build_record(job, history=[history_entry("submitted", stamped=False)], stable=True)
        )
        self.assertEqual(once, twice)

    def test_a_retried_server_submission_uploads_the_same_record(self):
        # The record is in the submission's manifest; a retry of the same job,
        # after the first attempt filled in the server's ids, must match it.
        from job_manager.server_backend import _as_submitted

        job = make_job(note="n", input_files=["/opt/work/mol.inp"])
        before = job_metadata.dumps(build_record(_as_submitted(job), stable=True))
        job.server_job_id = job.remote_job_id = job.remote_dir = "s-1"
        job.state, job.submitted_at, job.last_error = "PENDING", 123.0, "lost reply"
        after = job_metadata.dumps(build_record(_as_submitted(job), stable=True))
        self.assertEqual(before, after)

    def test_anything_else_is_not_read_as_a_record(self):
        self.assertIsNone(job_metadata.parse(""))
        self.assertIsNone(job_metadata.parse("not json"))
        self.assertIsNone(job_metadata.parse(json.dumps({"format": "other"})))
        self.assertIsNone(job_metadata.parse("MISSING"))


class TestItsName(unittest.TestCase):
    def test_a_directory_made_for_the_job_uses_the_shared_name(self):
        self.assertEqual(metadata_name_for(make_job()), METADATA_NAME)

    def test_a_directory_the_user_chose_gets_one_per_job(self):
        # Several jobs may share it, exactly as with the sentinel.
        name = metadata_name_for(make_job(id="abc123", remote_dir_provided=True))
        self.assertEqual(name, ".moleditpy_job_abc123.json")

    def test_both_records_are_the_plugins_files_not_results(self):
        for name in (METADATA_NAME, ".moleditpy_job_abc.json", SERVER_METADATA_NAME):
            self.assertTrue(is_plugin_file(name), name)
        self.assertFalse(is_plugin_file("moleditpy_job.json"))

    def test_a_staged_copy_left_behind_is_not_a_result(self):
        self.assertTrue(is_plugin_file(".moleditpy_job.json.4242.tmp"))

    def test_an_input_cannot_take_the_records_name(self):
        job = make_job()
        with self.assertRaises(ValueError):
            runner.check_job_file_conflicts(
                job, runner.get_scheduler("slurm"), ["/opt/work/" + METADATA_NAME]
            )


class TestWrittenAtSubmission(unittest.TestCase):
    def setUp(self):
        self.host = make_host()
        self.transport = FakeTransport(self.host).when("sbatch", stdout="4823917\n")
        self.transport.when("pwd -P", stdout="banner\n/home/tester/jobs/x\ntester\nlogin01\n")

    def submit(self):
        job = Job(name="opt", host_id=self.host.id, scheduler="slurm", note="why")
        return runner.submit_job(self.transport, self.host, make_preset(), job, [])

    def test_the_record_is_staged_then_renamed_beside_the_sentinel(self):
        job = self.submit()
        staged = [remote for _local, remote in self.transport.uploads if ".moleditpy_job" in remote]
        self.assertEqual(len(staged), 1)
        self.assertTrue(staged[0].endswith(".tmp"))
        self.assertTrue(self.transport.ran(f"{job.remote_dir}/{METADATA_NAME}"))
        self.assertTrue(any(cmd.startswith("mv -f") for cmd in self.transport.commands))

    def test_it_says_what_the_host_said_about_itself(self):
        self.submit()
        text = next(
            text
            for remote, text in self.transport.uploaded_text.items()
            if ".moleditpy_job" in remote
        )
        record = json.loads(text)
        self.assertEqual(record["execution"]["absolute_dir"], "/home/tester/jobs/x")
        self.assertEqual(record["execution"]["run_as"], "tester")
        self.assertEqual(record["execution"]["run_on"], "login01")
        self.assertEqual(record["job"]["remote_job_id"], "4823917")
        self.assertEqual(record["history"][0]["event"], "submitted")
        self.assertEqual(record["history"][0]["note"], "why")

    def test_a_record_that_cannot_be_written_does_not_fail_the_submission(self):
        self.transport.when("mv -f", rc=1, stderr="Permission denied")
        job = self.submit()
        self.assertEqual(job.state, STATE_SUBMITTED)
        self.assertEqual(job.remote_job_id, "4823917")


class TestBroughtAlongWithEveryDownload(TempCase):
    def test_record_and_sentinel_come_whatever_the_patterns_say(self):
        transport = FakeTransport(make_host()).when("ls -p -1", stdout="mol.out\n")
        job = make_job(remote_dir="/remote/opt", fetch_globs=["*.out"])
        downloaded = runner.fetch_results(transport, job, self.root)
        requested = [remote for remote, _local in transport.downloads]
        self.assertIn("/remote/opt/" + METADATA_NAME, requested)
        self.assertIn("/remote/opt/" + SENTINEL_NAME, requested)
        # ...and neither is counted as a result.
        self.assertEqual([os.path.basename(p) for p in downloaded], ["mol.out"])

    def test_two_jobs_in_one_folder_keep_their_own_outcome(self):
        # Results go beside the input by default, so folders are shared.
        for ident, stem, rc in (("a1", "mol1", "1"), ("b2", "mol2", "0")):
            job = make_job(
                id=ident,
                name=stem,
                remote_dir=f"/remote/{stem}",
                input_files=[f"/opt/work/{stem}.inp"],
                fetch_globs=[],
                download_all=True,
            )
            record = json.dumps(build_record(job))
            listing = f"{stem}.out\n{METADATA_NAME}\n{SENTINEL_NAME}\n"
            transport = FakeTransport(make_host()).when("find ", stdout=listing)
            transport.when("ls -p -1", stdout=listing)
            contents = {METADATA_NAME: record, SENTINEL_NAME: rc + "\n"}

            def download(remote, local, contents=contents):
                write(local, contents.get(remote.rsplit("/", 1)[-1], "out\n"))

            transport.download = download
            downloaded = runner.fetch_results(transport, job, self.root)
            self.assertEqual([os.path.basename(p) for p in downloaded], [f"{stem}.out"])
        jobs = {job.id: job for job in scan_folder(self.root).jobs}
        self.assertEqual(jobs["a1"].state, STATE_FAILED)
        self.assertEqual(jobs["b2"].state, STATE_DONE)
        self.assertEqual([os.path.basename(p) for p in jobs["a1"].downloaded_files], ["mol1.out"])

    def test_a_job_with_no_record_downloads_as_before(self):
        transport = FakeTransport(make_host()).when("ls -p -1", stdout="mol.out\n")
        transport.fail_downloads = (METADATA_NAME, SENTINEL_NAME)
        job = make_job(remote_dir="/remote/opt", fetch_globs=["*.out"])
        downloaded = runner.fetch_results(transport, job, self.root)
        self.assertEqual([os.path.basename(p) for p in downloaded], ["mol.out"])


class TestRebuildFromAFolder(TempCase):
    def record_in(self, directory: str, job: Job, host=None, events=()) -> None:
        os.makedirs(directory, exist_ok=True)
        write_local_record(job, host, directory, events)

    def test_a_recorded_job_comes_back_whole_with_its_host(self):
        host = make_host()
        job = make_job(
            id="jobA",
            name="opt",
            remote_dir="/remote/opt",
            remote_job_id="99",
            note="second thought",
            note_history=[{"event": "note", "note": "first thought", "at": 1.0}],
            preset={"command_template": "orca {input}"},
            command="/opt/orca/orca mol.inp > mol.out",
        )
        directory = self.path("opt")
        self.record_in(directory, job, host)
        write(os.path.join(directory, "mol.out"))
        write(os.path.join(directory, SENTINEL_NAME), "0\n")

        [found] = scan_folder(self.root, hosts={host.id: host}).jobs
        self.assertEqual(found.id, "jobA")
        self.assertEqual(found.host_id, host.id)
        self.assertEqual(found.remote_job_id, "99")
        self.assertEqual(found.note, "second thought")
        self.assertEqual(found.note_history[0]["note"], "first thought")
        self.assertEqual(found.preset["command_template"], "orca {input}")
        # The script it ran is not downloaded; the record is the only copy here.
        self.assertEqual(found.command, "/opt/orca/orca mol.inp > mol.out")
        self.assertEqual(found.state, STATE_DONE)
        self.assertEqual(found.local_dir, directory)
        self.assertEqual([os.path.basename(p) for p in found.downloaded_files], ["mol.out"])

    def test_the_host_is_found_again_by_machine_and_account(self):
        # A new computer: same cluster, a profile with a different id.
        old = make_host(id="old")
        new = make_host(id="new", name="the cluster again")
        directory = self.path("opt")
        self.record_in(directory, make_job(host_id="old", remote_dir="/r"), old)
        write(os.path.join(directory, "mol.out"))
        [found] = scan_folder(self.root, hosts={new.id: new}).jobs
        self.assertEqual(found.host_id, "new")

    def test_the_sentinel_decides_a_failure(self):
        directory = self.path("opt")
        self.record_in(directory, make_job(remote_dir="/r"))
        write(os.path.join(directory, "mol.out"))
        write(os.path.join(directory, SENTINEL_NAME), "3\n")
        [found] = scan_folder(self.root).jobs
        self.assertEqual((found.state, found.rc), (STATE_FAILED, 3))

    def test_without_a_sentinel_the_recorded_outcome_is_used(self):
        directory = self.path("opt")
        self.record_in(
            directory,
            make_job(remote_dir="/r"),
            events=[history_entry("finished", state="FAILED", rc=2)],
        )
        write(os.path.join(directory, "mol.out"))
        [found] = scan_folder(self.root).jobs
        self.assertEqual((found.state, found.rc), ("FAILED", 2))

    def test_a_cancelled_job_without_a_sentinel_comes_back_cancelled(self):
        directory = self.path("opt")
        self.record_in(directory, make_job(remote_dir="/r"), events=[history_entry("cancelled")])
        write(os.path.join(directory, "mol.out"))
        [found] = scan_folder(self.root).jobs
        self.assertEqual(found.state, "CANCELLED")

    def test_a_shared_directory_gives_each_job_its_own_outputs(self):
        directory = self.path("shared")
        for ident, stem in (("a1", "mol1"), ("b2", "mol2")):
            job = make_job(
                id=ident,
                name=stem,
                remote_dir="/r",
                remote_dir_provided=True,
                input_files=[f"/opt/work/{stem}.inp"],
            )
            self.record_in(directory, job)
            write(os.path.join(directory, f"{stem}.out"))
        jobs = {job.id: job for job in scan_folder(self.root).jobs}
        self.assertEqual(set(jobs), {"a1", "b2"})
        self.assertEqual([os.path.basename(p) for p in jobs["a1"].downloaded_files], ["mol1.out"])
        self.assertEqual([os.path.basename(p) for p in jobs["b2"].downloaded_files], ["mol2.out"])

    def test_a_job_servers_record_alone_is_enough(self):
        directory = self.path("server_job")
        write(
            os.path.join(directory, SERVER_METADATA_NAME),
            json.dumps(
                {
                    "format": SERVER_FORMAT,
                    "version": 1,
                    "server_id": "srv1",
                    "job": {
                        "id": "s-1",
                        "name": "from the web page",
                        "note": "web",
                        "state": "DONE",
                        "exit_code": 0,
                        "owner_id": "u1",
                    },
                }
            ),
        )
        write(os.path.join(directory, "mol.out"))
        [found] = scan_folder(self.root).jobs
        self.assertEqual(found.name, "from the web page")
        self.assertEqual(found.server_job_id, "s-1")
        self.assertEqual(found.server_id, "srv1")
        self.assertEqual(found.state, "DONE")

    def test_a_job_servers_note_history_comes_back_too(self):
        directory = self.path("server_job")
        write(
            os.path.join(directory, SERVER_METADATA_NAME),
            json.dumps(
                {
                    "format": SERVER_FORMAT,
                    "job": {"id": "s-1", "name": "web", "state": "DONE"},
                    "note_history": [
                        {"at": 1.0, "note": "first", "by": "alice"},
                        {"at": 2.0, "note": "second", "by": "bob"},
                    ],
                }
            ),
        )
        write(os.path.join(directory, "mol.out"))
        [found] = scan_folder(self.root).jobs
        self.assertEqual([e["note"] for e in found.note_history], ["first", "second"])

    def test_a_record_with_no_outputs_yet_still_lists_the_job(self):
        self.record_in(self.path("waiting"), make_job(remote_dir="/r"))
        self.assertEqual(len(scan_folder(self.root).jobs), 1)

    def test_a_damaged_record_falls_back_to_the_files(self):
        directory = self.path("opt")
        write(os.path.join(directory, METADATA_NAME), "{ not json")
        write(os.path.join(directory, "mol.out"))
        [found] = scan_folder(self.root).jobs
        self.assertEqual(found.name, "opt")


class TestWritingFromAJobList(TempCase):
    def test_an_existing_record_is_extended_not_replaced(self):
        job = make_job(remote_dir="/r")
        write_local_record(job, None, self.root, [history_entry("submitted")])
        write_local_record(job, None, self.root, [history_entry("recorded")])
        record = job_metadata.read_file(self.path(METADATA_NAME))
        self.assertEqual([e["event"] for e in record["history"]], ["submitted", "recorded"])
        self.assertEqual([name for name in os.listdir(self.root) if name.endswith(".tmp")], [])

    def test_moved_results_are_found_by_folder_name_then_by_file(self):
        write(self.path("moved", "2026_opt_job1", "mol.out"))
        write(self.path("moved", "elsewhere", "freq.out"))
        index = FolderIndex(self.path("moved"))
        by_dir = make_job(local_dir="/old/place/2026_opt_job1")
        by_file = make_job(local_dir="/old/gone", downloaded_files=["/old/gone/freq.out"])
        nothing = make_job(local_dir="/old/none", downloaded_files=["/old/none/x.out"])
        self.assertEqual(locate_job_folder(by_dir, index), self.path("moved", "2026_opt_job1"))
        self.assertEqual(locate_job_folder(by_file, index), self.path("moved", "elsewhere"))
        self.assertEqual(locate_job_folder(nothing, index), "")

    def test_a_second_job_in_the_same_folder_gets_a_file_of_its_own(self):
        first = make_job(id="a1", remote_dir="/r", note="first job")
        second = make_job(id="b2", remote_dir="/r", note="second job")
        write_local_record(first, None, self.root, [history_entry("submitted")])
        write_local_record(second, None, self.root, [history_entry("recorded")])
        kept = job_metadata.read_file(self.path(METADATA_NAME))
        self.assertEqual(kept["job"]["id"], "a1")
        self.assertEqual([e["event"] for e in kept["history"]], ["submitted"])
        own = job_metadata.read_file(self.path(".moleditpy_job_b2.json"))
        self.assertEqual(own["job"]["note"], "second job")
        self.assertEqual([e["event"] for e in own["history"]], ["recorded"])

    def test_another_jobs_record_is_never_merged_in(self):
        other = build_record(make_job(id="a1"), None, history=[history_entry("submitted")])
        record = build_record(make_job(id="b2"), None, previous=other)
        self.assertEqual(record["history"], [])

    def test_a_collecting_folder_names_each_record_after_its_job(self):
        for ident in ("a1", "b2"):
            write_local_record(make_job(id=ident), None, self.root, per_job_name=True)
        self.assertEqual(
            sorted(os.listdir(self.root)), [".moleditpy_job_a1.json", ".moleditpy_job_b2.json"]
        )
        self.assertEqual({job.id for job in scan_folder(self.root).jobs}, {"a1", "b2"})


class TestRestoringFromAHost(unittest.TestCase):
    def test_records_are_found_and_read_in_two_round_trips(self):
        host = make_host()
        record = build_record(make_job(id="jobA", remote_dir="/r/a", remote_job_id="1"), host)
        transport = FakeTransport(host)
        transport.when("find .", stdout="a/.moleditpy_job.json\nb/.moleditpy_job.json.1.tmp\n")
        transport.when("@@MOLEDITPY-RECORD@@", stdout="@@MOLEDITPY-RECORD@@\n" + json.dumps(record))
        records = runner.find_job_records(transport, host)
        self.assertEqual([r["job"]["id"] for r in records], ["jobA"])
        self.assertEqual(len(transport.commands), 2)

    def test_nothing_under_the_root_is_no_records(self):
        transport = FakeTransport(make_host())
        self.assertEqual(runner.find_job_records(transport, make_host()), [])

    def test_a_restored_job_belongs_to_the_host_it_names(self):
        host = make_host()
        record = build_record(make_job(id="jobA", host_id=host.id, remote_dir="/r"), host)
        job = job_from_records(record, None, {host.id: host})
        self.assertEqual(job.host_id, host.id)
        self.assertFalse(job.downloaded)


@unittest.skipUnless(BASH, "needs a bash that can run a script")
class TestTheCommandsInARealShell(TempCase):
    """Text assertions pass on a command a real shell would reject."""

    def run_bash(self, command: str) -> str:
        result = subprocess.run([BASH, "-c", command], capture_output=True, text=True, timeout=30)
        return result.stdout

    def test_records_are_found_read_and_moved_into_place(self):
        root = bash_path(self.root)
        write(self.path("job one", ".moleditpy_job.json"), '{"format": "moleditpy-job"}')
        write(self.path("job one", "mol.out"))
        found = self.run_bash(dialect.POSIX.find_named(root, 2, ".moleditpy_job"))
        self.assertEqual(found.splitlines(), ["job one/.moleditpy_job.json"])
        read = self.run_bash(
            dialect.POSIX.read_files([root + "/job one/.moleditpy_job.json"], "@@M@@")
        )
        self.assertIn('"format": "moleditpy-job"', read)
        write(self.path("job one", "staged.tmp"), "new")
        self.run_bash(
            dialect.POSIX.move(root + "/job one/staged.tmp", root + "/job one/.moleditpy_job.json")
        )
        with open(self.path("job one", ".moleditpy_job.json"), encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "new")

    def test_the_host_reports_directory_account_and_machine(self):
        os.makedirs(self.path("job dir"))
        lines = self.run_bash(dialect.POSIX.where_am_i(bash_path(self.path("job dir")))).split("\n")
        lines = [line for line in lines if line]
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[0].endswith("job dir"))


POWERSHELL = shutil.which("pwsh") or shutil.which("powershell")


@unittest.skipUnless(POWERSHELL and os.name == "nt", "needs Windows PowerShell")
class TestTheCommandsInPowerShell(TempCase):
    def run_ps(self, command: str) -> str:
        result = subprocess.run(
            [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", command],
            capture_output=True,
            text=True,
            timeout=60,
        )
        return result.stdout

    def test_records_are_found_and_moved_into_place(self):
        write(self.path("job one", ".moleditpy_job.json"), "{}")
        write(self.path("job one", "mol.out"))
        found = self.run_ps(dialect.POWERSHELL.find_named(self.root, 2, ".moleditpy_job"))
        self.assertEqual(found.strip(), "job one/.moleditpy_job.json")
        write(self.path("job one", "staged.tmp"), "new")
        self.run_ps(
            dialect.POWERSHELL.move(
                self.path("job one", "staged.tmp"), self.path("job one", ".moleditpy_job.json")
            )
        )
        with open(self.path("job one", ".moleditpy_job.json"), encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "new")

    def test_a_short_83_path_still_gives_names_relative_to_it(self):
        # The Windows runner's temp folder is C:\Users\RUNNER~1\...: Resolve-Path
        # kept that form while the files came back under the long one.
        write(self.path("long directory name", "job one", ".moleditpy_job.json"), "{}")
        short = self.run_ps(
            "(New-Object -ComObject Scripting.FileSystemObject).GetFolder("
            + dialect.POWERSHELL.quote(self.path("long directory name"))
            + ").ShortPath"
        ).strip()
        found = self.run_ps(dialect.POWERSHELL.find_named(short, 2, ".moleditpy_job"))
        self.assertEqual(found.strip(), "job one/.moleditpy_job.json")
        listed = self.run_ps(dialect.POWERSHELL.list_tree(short, 2))
        self.assertEqual(listed.strip(), "job one/.moleditpy_job.json")

    def test_the_host_reports_directory_account_and_machine(self):
        os.makedirs(self.path("job dir"))
        lines = [
            line
            for line in self.run_ps(
                dialect.POWERSHELL.where_am_i(self.path("job dir"))
            ).splitlines()
            if line
        ]
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[0].endswith("job dir"))


if __name__ == "__main__":
    unittest.main()
