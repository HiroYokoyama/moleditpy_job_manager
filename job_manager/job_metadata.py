"""A record of each job, kept in the job's own directory beside its sentinel.

The job list on this machine is the only place that knew where a job ran,
on which host, under which account, with which settings and why. Lose the
list -- a new computer, a cleared list, a results folder copied somewhere --
and all that is left is a directory of files. So the same facts are written
into the job directory itself, where the sentinel already sits, and travel
with every download. A job list can then be rebuilt from either copy.

Two files, written by two programs:

``.moleditpy_job.json`` (or ``.moleditpy_job_<id>.json`` in a directory the
user prepared and may share with other jobs, the same rule the sentinel
follows) is written by Job Manager: the job record itself, who submitted it
from which machine, the host profile it used, and a history of what happened
to it -- including every note it has had, since a note can be rewritten.

``.moleditpy_server_job.json`` is written by a Job Server about a job it runs:
the server's own facts (its job id, owner, the account and machine the job
ran under, its working directory). It is the server's file; this module only
reads it.

Pure stdlib and :mod:`models`: no Qt, nothing that reaches a host.
"""

from __future__ import annotations

import getpass
import json
import os
import platform
import socket
import time
from typing import Any, Dict, Iterable, List, Optional

from .models import Job, sanitize_name

#: Prefix of the record Job Manager writes. Every name starting with it is the
#: plugin's own file, never a result.
METADATA_PREFIX = ".moleditpy_job"
METADATA_NAME = METADATA_PREFIX + ".json"
#: The record a Job Server writes about a job it runs.
SERVER_METADATA_PREFIX = ".moleditpy_server_job"
SERVER_METADATA_NAME = SERVER_METADATA_PREFIX + ".json"

FORMAT = "moleditpy-job"
SERVER_FORMAT = "moleditpy-server-job"
FORMAT_VERSION = 1

#: Largest record read back. A record is a few kilobytes; anything far beyond
#: that is not one, and is not worth holding in memory to find out.
MAX_RECORD_BYTES = 4 * 1024 * 1024
#: History entries kept. A note edited every minute for a year would otherwise
#: grow the file without bound; the oldest entries go first.
MAX_HISTORY = 500

#: Job fields left out of the record: they describe this machine's copy of the
#: job (what has been fetched here, where it sits in this list), not the job.
_LOCAL_ONLY = frozenset(
    {
        "downloaded",
        "downloaded_files",
        "download_stamps",
        "input_digests",
        "number",
        "server_queue_ahead",
        "updated_at",
    }
)

#: Host profile fields worth recording. Deliberately not the key paths,
#: credentials, ssh options or login commands: the record is a file that is
#: copied around with results, and none of those identify the job.
_HOST_FIELDS = (
    "id",
    "name",
    "backend",
    "scheduler",
    "hostname",
    "username",
    "port",
    "jump_host",
    "remote_root",
    "equal_path",
    "concurrency_mode",
    "server_url",
    "server_id",
)


def metadata_name_for(job: Job) -> str:
    """The record's name in this job's directory.

    Shared default in a directory the plugin made for the job; per job in one
    the user prepared, for the reason :func:`runner.name_job_files` gives.
    """
    if job.remote_dir_provided:
        return f"{METADATA_PREFIX}_{sanitize_name(job.id, fallback='job')}.json"
    return METADATA_NAME


def local_name_for(job: Job, name: str) -> str:
    """The name a job's record or exit-code file gets in a results folder here.

    Always per job: results go beside the input by default, so a folder holds
    many jobs, and under the shared names each download replaced the last one's.
    """
    tag = "_" + sanitize_name(job.id, fallback="job")
    stem, extension = os.path.splitext(name) if name.endswith(".json") else (name, "")
    return name if stem.endswith(tag) else f"{stem}{tag}{extension}"


def is_metadata_name(name: str) -> bool:
    """True for either record, by its leaf name."""
    leaf = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    return leaf.startswith((METADATA_PREFIX, SERVER_METADATA_PREFIX)) and leaf.endswith(".json")


def _safe(call, fallback: str = "") -> str:
    try:
        return str(call() or fallback)
    except Exception:  # noqa: BLE001 - any platform probe may fail; it is only a label
        return fallback


def this_machine() -> Dict[str, str]:
    """Who and where is acting here: account, machine, operating system."""
    return {
        "user": _safe(getpass.getuser),
        "machine": _safe(socket.gethostname) or _safe(platform.node),
        "os": _safe(platform.platform),
    }


def _now() -> Dict[str, Any]:
    stamp = time.time()
    return {"at": stamp, "at_text": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(stamp))}


def history_entry(event: str, *, stamped: bool = True, **details: Any) -> Dict[str, Any]:
    """One line of the job's history, stamped with when and by whom.

    ``stamped=False`` leaves the time out, for a record that must come out
    byte-identical when the same submission is retried (see ``stable``).
    """
    entry: Dict[str, Any] = {"event": event, **(_now() if stamped else {}), "by": this_machine()}
    for key, value in details.items():
        # A note is kept even when empty: clearing one is a change to record.
        if value is not None and (key == "note" or value not in ("", [], {})):
            entry[key] = value
    return entry


def describe_host(host) -> Dict[str, Any]:
    if host is None:
        return {}
    return {name: getattr(host, name) for name in _HOST_FIELDS if hasattr(host, name)}


def _job_fields(job: Job) -> Dict[str, Any]:
    # The command stays in: the script beside it on the host is not among the
    # files a download brings back, and a job rebuilt from its results folder
    # would otherwise not say what it ran.
    return {key: value for key, value in job.to_dict().items() if key not in _LOCAL_ONLY}


def build_record(
    job: Job,
    host=None,
    *,
    plugin_version: str = "",
    execution: Optional[Dict[str, Any]] = None,
    history: Iterable[Dict[str, Any]] = (),
    previous: Optional[Dict[str, Any]] = None,
    stable: bool = False,
) -> Dict[str, Any]:
    """The whole record for ``job``.

    ``stable`` leaves out the time it was written. A record uploaded to a Job
    Server is part of the submission's manifest, and a retried submission
    with a different manifest is refused as a different request; the server
    records the time itself.

    ``previous`` is the record already on the host, when there is one: its
    history and what it found out about the execution are kept, so a second
    machine updating the record extends it instead of replacing it.
    ``execution`` is what the host itself reported -- the account the job runs
    under and the absolute directory -- which this side cannot know alone.
    """
    previous = previous if isinstance(previous, dict) else {}
    if (previous.get("job") or {}).get("id") not in (None, job.id):
        # Another job's record: its history and submitter are not this job's.
        previous = {}
    old_history = previous.get("history") if isinstance(previous.get("history"), list) else []
    merged_history = _merge_history(old_history, list(history))
    old_execution = previous.get("execution") if isinstance(previous.get("execution"), dict) else {}
    old_submitter = previous.get("submitter") if isinstance(previous.get("submitter"), dict) else {}
    local_dirs = sorted(
        {os.path.dirname(os.path.abspath(path)) for path in job.input_files or [] if path}
    )
    submitter = old_submitter or {
        **this_machine(),
        "input_files": list(job.input_files or []),
        "input_directories": local_dirs,
    }
    return {
        "format": FORMAT,
        "version": FORMAT_VERSION,
        "writer": {"program": "MoleditPy Job Manager", "version": plugin_version},
        "updated": {**({} if stable else _now()), "by": this_machine()},
        "job": _job_fields(job),
        "host": describe_host(host) or previous.get("host") or {},
        "submitter": submitter,
        "execution": {
            **old_execution,
            **{
                key: value
                for key, value in {
                    "remote_dir": job.remote_dir,
                    "remote_dir_provided": job.remote_dir_provided,
                    "remote_input": job.remote_input,
                    "remote_job_id": job.remote_job_id,
                    "scheduler": job.scheduler,
                    "script_name": job.script_name,
                    "sentinel_name": job.sentinel_name,
                    "log_file": job.log_file,
                    "metadata_name": metadata_name_for(job),
                    "server_job_id": job.server_job_id,
                    "server_id": job.server_id,
                }.items()
                if value not in (None, "")
            },
            **(execution or {}),
        },
        "history": merged_history,
    }


def _merge_history(
    older: List[Dict[str, Any]], newer: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """Both histories, each entry once, oldest first, capped."""
    seen = set()
    merged: List[Dict[str, Any]] = []
    for entry in [*older, *newer]:
        if not isinstance(entry, dict):
            continue
        key = json.dumps(entry, sort_keys=True, ensure_ascii=False, default=str)
        if key in seen:
            continue
        seen.add(key)
        merged.append(entry)
    merged.sort(key=lambda entry: _number(entry.get("at")))
    return merged[-MAX_HISTORY:]


def _number(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0


def dumps(record: Dict[str, Any]) -> str:
    return json.dumps(record, ensure_ascii=False, indent=1, sort_keys=True, default=str) + "\n"


def parse(text: str, expected: str = FORMAT) -> Optional[Dict[str, Any]]:
    """The record in ``text``, or None if it is not one this version reads.

    A newer format version is still read: every field is looked up by name and
    anything unknown is ignored, which is the same promise the job list makes.
    """
    if not text or len(text) > MAX_RECORD_BYTES:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("format") != expected:
        return None
    return data


def read_file(path: str, expected: str = FORMAT) -> Optional[Dict[str, Any]]:
    try:
        if os.path.getsize(path) > MAX_RECORD_BYTES:
            return None
        with open(path, "r", encoding="utf-8") as handle:
            return parse(handle.read(), expected)
    except (OSError, UnicodeDecodeError):
        return None


def write_local_record(
    job: Job,
    host,
    directory: str,
    events: Iterable[Dict[str, Any]] = (),
    plugin_version: str = "",
    per_job_name: bool = False,
) -> str:
    """Write (or extend) the record in a folder on this machine; its path.

    For a results folder: the same record the host keeps, so the folder can
    be turned back into a job list without the host. Merged with any record
    already there, and replaced in one rename.

    ``per_job_name`` names the file after the job even where the shared name
    would do: for a folder that collects the records of many jobs.
    """
    name = (
        f"{METADATA_PREFIX}_{sanitize_name(job.id, fallback='job')}.json"
        if per_job_name
        else metadata_name_for(job)
    )
    path = os.path.join(directory, name)
    own = os.path.join(directory, local_name_for(job, METADATA_NAME))
    if os.path.isfile(own):
        # Brought here by a download.
        path = own
    previous = read_file(path)
    if previous is not None and (previous.get("job") or {}).get("id") not in (None, job.id):
        # Two jobs downloaded into one folder: the second keeps a file of its
        # own rather than taking over the first one's.
        path = os.path.join(
            directory, f"{METADATA_PREFIX}_{sanitize_name(job.id, fallback='job')}.json"
        )
        previous = read_file(path)
    record = build_record(
        job,
        host,
        plugin_version=plugin_version,
        history=events,
        previous=previous,
    )
    staging = f"{path}.{os.getpid()}.tmp"
    try:
        with open(staging, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(dumps(record))
        os.replace(staging, path)
    except OSError:
        try:
            os.unlink(staging)
        except OSError:
            pass
        raise
    return path


class FolderIndex:
    """Where every folder name and file name occurs under one root.

    Walked once, so matching a thousand jobs against a folder does not walk
    it a thousand times.
    """

    def __init__(self, root: str, max_depth: int = 4, max_dirs: int = 5000) -> None:
        self.root = os.path.abspath(root)
        self.by_name: Dict[str, str] = {}
        self.by_file: Dict[str, str] = {}
        base_depth = self.root.rstrip(os.sep).count(os.sep)
        for seen, (directory, subdirectories, names) in enumerate(os.walk(self.root)):
            if seen >= max_dirs:
                break
            subdirectories[:] = sorted(name for name in subdirectories if not name.startswith("."))
            if directory.rstrip(os.sep).count(os.sep) - base_depth >= max_depth:
                subdirectories[:] = []
            if directory != self.root:
                self.by_name.setdefault(os.path.basename(directory), directory)
            for name in names:
                self.by_file.setdefault(name, directory)


def locate_job_folder(job: Job, index: "FolderIndex") -> str:
    """The folder in ``index`` that holds this job's results, or "".

    For results that were moved after downloading: a folder with the same
    name as the one the job downloaded into, else one that holds a file of
    the same name as one it downloaded. A file name shared by many jobs
    (``mol.out`` everywhere) is a guess, so the folder name is tried first.
    """
    if job.local_dir:
        wanted = os.path.basename(os.path.normpath(job.local_dir))
        if wanted in index.by_name:
            return index.by_name[wanted]
    for path in job.downloaded_files or []:
        found = index.by_file.get(os.path.basename(path or ""))
        if found:
            return found
    return ""


def note_history(record: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Every note the job has had, oldest first, from either record."""
    entries = (record or {}).get("history") or []
    return [
        entry
        for entry in entries
        if isinstance(entry, dict)
        and entry.get("event") in ("note", "note_changed", "submitted")
        and "note" in entry
    ]


def job_from_records(
    record: Optional[Dict[str, Any]],
    server_record: Optional[Dict[str, Any]] = None,
    hosts: Optional[Dict[str, Any]] = None,
) -> Optional[Job]:
    """A job rebuilt from what its directory says about it.

    ``hosts`` is this machine's host profiles: the job is attached to the one
    it ran on if that still exists -- by id, else by the same machine and
    account, else by the same Job Server -- so it can be polled and fetched
    like any other. Otherwise it keeps the recorded host name and no profile.
    """
    if record is None and server_record is None:
        return None
    data: Dict[str, Any] = dict((record or {}).get("job") or {})
    server = server_record or {}
    server_job = server.get("job") if isinstance(server.get("job"), dict) else {}
    if server_job:
        # The server's own facts win for what only the server knows.
        for key in ("name", "note", "fetch_globs", "auto_download", "chain_any"):
            if key in server_job and key not in data:
                data[key] = server_job[key]
        for source, target in (
            ("id", "server_job_id"),
            ("id", "remote_job_id"),
            ("id", "remote_dir"),
            ("owner_id", "owner_user_id"),
            ("execution_os", "execution_os"),
            ("server_id", "server_id"),
            ("state", "last_server_state"),
        ):
            value = server_job.get(source) or server.get(source)
            if value:
                data[target] = value
        for key in ("submitted_at", "started_at", "ended_at"):
            if server_job.get(key):
                data["finished_at" if key == "ended_at" else key] = server_job[key]
    if not data.get("note_history") and isinstance(server.get("note_history"), list):
        # A job from the server's web page has no Job Manager record; its notes
        # are only in the server's.
        data["note_history"] = [
            {key: entry.get(key) for key in ("at", "note", "by") if key in entry}
            for entry in server["note_history"]
            if isinstance(entry, dict)
        ]
    job = Job.from_dict(data)
    job.downloaded = False
    job.downloaded_files = []
    job.download_stamps = {}
    host = _match_host(record, server, hosts or {})
    if host is not None:
        job.host_id = host.id
        job.host_name = host.name
    elif not job.host_name:
        recorded = (record or {}).get("host") or {}
        job.host_name = str(recorded.get("name") or server.get("server_name") or "")
    return job


def _match_host(record, server, hosts: Dict[str, Any]):
    recorded = (record or {}).get("host") or {}
    host = hosts.get(recorded.get("id") or "")
    if host is not None:
        return host
    server_id = (server or {}).get("server_id") or recorded.get("server_id")
    for candidate in hosts.values():
        if server_id and getattr(candidate, "server_id", "") == server_id:
            return candidate
    if recorded.get("hostname"):
        for candidate in hosts.values():
            if (
                getattr(candidate, "hostname", "") == recorded.get("hostname")
                and getattr(candidate, "username", "") == recorded.get("username", "")
                and getattr(candidate, "backend", "") == recorded.get("backend", "")
            ):
                return candidate
    return None


__all__ = [
    "FORMAT",
    "FORMAT_VERSION",
    "FolderIndex",
    "METADATA_NAME",
    "METADATA_PREFIX",
    "SERVER_FORMAT",
    "SERVER_METADATA_NAME",
    "build_record",
    "describe_host",
    "dumps",
    "history_entry",
    "is_metadata_name",
    "job_from_records",
    "locate_job_folder",
    "local_name_for",
    "metadata_name_for",
    "note_history",
    "parse",
    "read_file",
    "write_local_record",
    "this_machine",
]
