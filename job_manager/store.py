"""Persistence for host profiles, submit presets and the job database.

Both files live in ``~/.moleditpy/job_manager/`` -- outside the plugin folder,
since the Plugin Installer replaces the whole package directory on update and
carries over only a file literally named ``settings.json``.

* ``settings.json`` -- hosts, presets and preferences.
* ``jobs.pmejdb`` -- the tracked jobs in SQLite. Global on purpose; HPC jobs outlive both
  the open project and the application session.

Settings and legacy JSON lists use atomic replacement. New job lists use
SQLite transactions. Legacy files are converted only by an explicit Convert action.
"""

from __future__ import annotations

import csv
import json
import logging
import math
import os
import time
import tempfile
from copy import deepcopy
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

from .job_dependencies import DependencyGraph
from . import job_database
from .job_dependencies import _will_run as _will_run
from .models import (
    STATE_DONE,
    STATE_DOWNLOADING,
    STATE_FAILED,
    STATE_LOST,
    STATE_UPLOADING,
    TERMINAL_STATES,
    HostProfile,
    Job,
    SubmitPreset,
    assign_job_numbers,
    sanitize_name,
)
from .store_io import (
    _FORMULA_LEAD as _FORMULA_LEAD,
)
from .store_io import (
    atomic_write_json as atomic_write_json,
)
from .store_io import (
    csv_safe as csv_safe,
)
from .store_io import (
    read_json as read_json,
)

SETTINGS_FILENAME = "settings.json"

#: MoleditPy's extension for a saved job list, alongside .pmeprj for projects
#: SQLite for new lists; legacy .pmejbs JSON remains readable and writable.
JOB_EXTENSION = job_database.EXTENSION
LEGACY_JOB_EXTENSION = ".pmejbs"
JOB_EXTENSIONS = (JOB_EXTENSION, LEGACY_JOB_EXTENSION)
JOBS_FILENAME = "jobs" + JOB_EXTENSION
JOB_LIST_VERSION = 2
#: Read and saved in place until an explicit conversion.
LEGACY_JOBS_FILENAME = "jobs.json"

#: Cleared job lists are kept here rather than deleted.
ARCHIVE_DIRNAME = "archived"
ARCHIVE_PREFIX = "jobs_"

#: Column order of a CSV export.
EXPORT_COLUMNS = (
    "id",
    "name",
    "host",
    "scheduler",
    "queue_id",
    "state",
    "exit_code",
    "submitted",
    "started",
    "finished",
    "elapsed_seconds",
    "remote_dir",
    "local_dir",
    "downloaded",
    "command",
    "last_error",
    "note",
)

DEFAULT_POLL_INTERVAL = 120
#: Absolute floor. Low enough for a local test host or a short debug job;
#: anything faster is a busy loop, not a status check.
MIN_POLL_INTERVAL = 5
#: Below this the user is warned. A shared login node charges every `squeue`
#: to the whole cluster, and site admins do notice.
RECOMMENDED_MIN_POLL_INTERVAL = 30
MAX_POLL_INTERVAL = 3600
DEFAULT_PRUNE_DAYS = 90

DEFAULT_PREFS: Dict[str, Any] = {
    "poll_interval": DEFAULT_POLL_INTERVAL,
    "prune_days": DEFAULT_PRUNE_DAYS,
    "download_root": "",
    #: Results beside the job's input by default; download_root is the fallback.
    "download_beside_input": True,
    #: Off by default: results stay on the host until asked for. A job's record
    #: travels with any download, and Restore from Host finds it either way.
    "auto_download": False,
    #: Off: everything includes scratch files and checkpoints that can run to
    #: gigabytes. Only the default; each submission chooses for itself.
    "download_every_output": False,
    #: Off by default: a badge changes how MoleditPy looks in the task bar;
    #: the status bar counter is always there and costs nothing.
    "taskbar_badge": False,
    #: On by default, unlike the badge: transient, not a persistent look change.
    "notify_on_finish": True,
    #: Flash the task bar button / bounce the Dock icon when a job ends. Like
    #: a notification it is transient, and Qt skips it for the active window.
    "flash_on_finish": True,
    #: Progress on the job monitor's own task bar button (Windows). MoleditPy's
    #: button only gets it together with the badge, which is opt-in.
    "taskbar_progress": True,
    #: Off by default: closing the main window has always quit MoleditPy.
    "keep_running_in_tray": False,
    #: The "Jobs: ..." counter in MoleditPy's status bar.
    "status_bar_counter": True,
    #: ...and only for a MoleditPy session in which the Job Manager was opened:
    #: one that merely resumed tracking at load closes with MoleditPy.
    "keep_running_only_if_opened": True,
    #: Incoming-webhook URL (Slack/Discord/Teams/...). Empty until pasted in.
    "notify_webhook": "",
    #: Separate from the URL so pausing chat messages doesn't mean deleting
    #: (and later re-fetching) the webhook itself.
    "notify_chat": False,
    "last_input_dir": "",
    #: Which file type the input picker opens on. Empty means the first one.
    "input_filter": "",
    #: Read core count / memory request out of the input file. On, since that's
    #: what the queue actually schedules on.
    "scan_resources": True,
    #: The user's own command templates: [{"label": ..., "command": ...}].
    "command_templates": [],
    #: Remembered command per input extension: {".inp": {"command": ...,
    #: "fetch_globs": [...]}}. Disambiguates e.g. .inp (ORCA/CP2K/GAMESS all
    #: use it) once the user has answered once.
    "default_commands": {},
    #: The same, per host, used ahead of default_commands on that host:
    #: {host_id: {".inp": {"command": ..., "fetch_globs": [...]}}}.
    "host_default_commands": {},
    #: What a new submission opens on: "empty", "last" (the preset last
    #: submitted with on that host) or "default" (the host's starred preset).
    "submit_start_from": "default",
    #: {host_id: preset_id}, for submit_start_from.
    "last_presets": {},
    "default_presets": {},
    #: Defaults for a new job; the submit window changes them for one job.
    "open_result_default": False,
    "warn_duplicate_submission": True,
    #: Seconds between host-monitor samples. 0 means "not chosen"; the
    #: per-backend default applies.
    "host_monitor_interval": 0,
    #: Off, and nothing listens until it is switched on. The API lets any
    #: process running as this user submit jobs to the user's clusters, which
    #: is not a power to grant by default -- it is granted deliberately, once,
    #: under Extensions > Job Manager > Local API...
    "api_enabled": False,
    #: Port for that API on 127.0.0.1. A port already in use falls back to one
    #: the OS picks, which the endpoint file names either way.
    "api_port": 8765,
    #: Host ids in the order the user arranged them under Hosts. Empty, or a
    #: host missing from it, falls back to alphabetical after the listed ones.
    "host_order": [],
}


#: Overridable so tests never touch the real user directory.
DATA_DIR_ENV = "MOLEDITPY_JOB_MANAGER_DIR"


def _stamp(value: float) -> str:
    """A local ISO timestamp, or empty for "never happened"."""
    if not value:
        return ""
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(value))
    except (OverflowError, OSError, ValueError):
        return ""


#: States a worker thread owns while uploading/fetching. Nothing can still be
#: in one after a restart -- the thread that would move it on died with the process.
INTERRUPTED_STATES = frozenset({STATE_UPLOADING, STATE_DOWNLOADING})


def resolve_interrupted(job: Job) -> bool:
    """Give a job stranded mid-transfer an honest final state. True if changed.

    Neither UPLOADING nor DOWNLOADING is active or terminal, so a job left in
    one was invisible for good: neither polled nor pruned.
    """
    if job.state == STATE_UPLOADING:
        job.last_error = job.last_error or "Interrupted: MoleditPy closed during submission"
        job.touch(STATE_FAILED)
        return True
    if job.state == STATE_DOWNLOADING:
        if job.rc is None:
            job.touch(STATE_LOST)
        else:
            job.touch(STATE_DONE if job.rc == 0 else STATE_FAILED)
        return True
    return False


class JobsReload(NamedTuple):
    """What re-reading the job file off disk changed in this session."""

    added: int = 0
    updated: int = 0
    removed: int = 0

    @property
    def total(self) -> int:
        return self.added + self.updated + self.removed

    def summary(self) -> str:
        """One line for the monitor's log strip."""
        if not self.total:
            return "The job list is already up to date."
        parts = []
        if self.added:
            parts.append(f"{self.added} new")
        if self.updated:
            parts.append(f"{self.updated} changed")
        if self.removed:
            parts.append(f"{self.removed} removed elsewhere")
        return "Reloaded the job list: " + ", ".join(parts) + "."


def default_data_dir() -> str:
    """``~/.moleditpy/job_manager`` -- outside the replaceable plugin folder."""
    override = os.environ.get(DATA_DIR_ENV)
    if override:
        return os.path.abspath(os.path.expanduser(override))
    return os.path.join(os.path.expanduser("~"), ".moleditpy", "job_manager")


def default_download_root() -> str:
    """Where fetched results land unless the user picks somewhere else."""
    return os.path.join(default_data_dir(), "downloads")


#: Working copies: a remote file fetched to be looked at rather than kept, and
#: an input with its relay tags filled in on the way to the host.
CACHE_DIRNAME = "cache"
RELAY_DIRNAME = "relay"


def work_path(kind: str, name: str = "", directory: str = "") -> str:
    """A path under the plugin's own data directory. Creates nothing.

    Not under ``tempfile.gettempdir()``, which is where both of these used to
    live. On a multi-user machine that directory is shared: the name was
    predictable, so another user could create it first as a symlink and choose
    where the write landed, and whatever was written stayed there for them to
    read -- job inputs on the way up, downloaded results on the way back. Both
    are the user's own data and belong beside the rest of it.

    ``name`` is sanitised because a job id can come out of a ``.pmejbs`` file
    somebody else wrote, and it is a path segment here.
    """
    parts = [directory or default_data_dir(), kind]
    if name:
        parts.append(sanitize_name(name, fallback="job"))
    return os.path.join(*parts)


def ensure_work_dir(kind: str, name: str = "", directory: str = "") -> str:
    """:func:`work_path`, made to exist and readable only by this user."""
    path = work_path(kind, name, directory)
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


def _records(document: dict, key: str) -> list:
    value = document.get(key)
    return value if isinstance(value, list) else []


class JobStore:
    """In-memory models backed by settings JSON and SQLite/legacy job lists."""

    def __init__(self, directory: Optional[str] = None) -> None:
        self.directory = directory or default_data_dir()
        self.settings_path = os.path.join(self.directory, SETTINGS_FILENAME)
        self.default_jobs_path = os.path.join(self.directory, JOBS_FILENAME)
        if not os.path.exists(self.default_jobs_path):
            for legacy in ("jobs.pmejbs", LEGACY_JOBS_FILENAME):
                candidate = os.path.join(self.directory, legacy)
                if os.path.exists(candidate):
                    self.default_jobs_path = candidate
                    break
        self.jobs_path = self.default_jobs_path
        self.legacy_jobs_path = os.path.join(self.directory, LEGACY_JOBS_FILENAME)
        self.hosts: Dict[str, HostProfile] = {}
        self.presets: Dict[str, SubmitPreset] = {}
        self.jobs: Dict[str, Job] = {}
        #: True while the list in use was rebuilt from a folder rather than
        #: submitted from here. See :meth:`_document`.
        self.reconstructed = False
        self.prefs: Dict[str, Any] = dict(DEFAULT_PREFS)
        #: Ids removed on purpose in this session. Saving keeps jobs another
        #: instance wrote, and without this a removal would be undone by the
        #: very next save that read them back off disk.
        self._forgotten: set = set()
        #: Memo for :meth:`blocked_ids`, keyed by the chain state it was
        #: computed from.
        self._revision = 0
        self._blocked_key = -1
        self._blocked: frozenset = frozenset()
        #: What was last written to each file, so an unchanged document is not
        #: written again. See :meth:`_write_if_changed`.
        self._written: Dict[str, tuple] = {}
        self._baselines: Dict[str, dict] = {}
        self._opened_job_paths: set = set()
        self.load()

    # --- loading / saving ---------------------------------------------------

    def load(self) -> None:
        settings = read_json(self.settings_path, {}) or {}
        if not isinstance(settings, dict):
            settings = {}
        self.prefs = dict(DEFAULT_PREFS)
        incoming = settings.get("prefs")
        if isinstance(incoming, dict):
            self.prefs.update(incoming)
            for key, default in DEFAULT_PREFS.items():
                value = self.prefs.get(key)
                valid = isinstance(value, type(default))
                if isinstance(default, (int, float)) and not isinstance(default, bool):
                    try:
                        number = float(value)
                        valid = not isinstance(value, bool) and math.isfinite(number)
                    except (TypeError, ValueError, OverflowError):
                        valid = False
                    if valid and isinstance(value, str):
                        # "30" passed the check, then failed `limit_days <= 0`.
                        is_int = isinstance(default, int) and number.is_integer()
                        self.prefs[key] = int(number) if is_int else number
                        continue
                if not valid:
                    self.prefs[key] = default
        self.hosts = {}
        for raw in _records(settings, "hosts"):
            if not isinstance(raw, dict):
                continue
            host = HostProfile.from_dict(raw)
            self.hosts[host.id] = host
        self.presets = {}
        for raw in _records(settings, "presets"):
            if not isinstance(raw, dict):
                continue
            preset = SubmitPreset.from_dict(raw)
            self.presets[preset.id] = preset

        jobs_doc = self._read_jobs(self.jobs_path, {}) or {}
        if not isinstance(jobs_doc, dict):
            jobs_doc = {}
        self.jobs = {}
        for raw in _records(jobs_doc, "jobs"):
            if not isinstance(raw, dict):
                continue
            job = Job.from_dict(raw)
            self.jobs[job.id] = job
        assign_job_numbers(list(self.jobs.values()))
        self._remember_jobs()
        self.invalidate_chains()
        self._resolve_interrupted()

    def reload_jobs(self) -> JobsReload:
        """Take in what another Job Manager has done to the same job file.

        Two instances -- a second MoleditPy window, or the standalone monitor
        beside the plugin -- each hold the whole list in memory and only meet on
        *save*, where :meth:`_merged_jobs` keeps what the other one wrote. So a
        job submitted, finished or removed over there stays invisible here until
        somebody asks. This is that ask.

        Ours wins only where the disk copy is not newer, so a state the other
        instance polled is taken and a local edit made since is not overwritten.

        Two things are deliberately left alone. A job this session has mid
        transfer keeps its record: the worker thread moving it owns that state,
        and the file cannot know what it is about to become. And
        :func:`resolve_interrupted` is *not* run over what was just read --
        UPLOADING there means another instance is uploading right now, not that
        a process died, and settling it as FAILED would be a live job declared
        dead from the next window along.
        """
        if not os.path.exists(self.jobs_path):
            # An empty document is a list somebody cleared, and dropping our
            # jobs to match is right. A file that is not there at all is not
            # that: it has been moved, renamed or not written yet, and reading
            # it as "everything was removed" would empty the table over it.
            return JobsReload()
        payload = self._read_jobs(self.jobs_path, None)
        if not isinstance(payload, dict):
            # Unreadable is not empty: a file caught mid-copy, or damaged, would
            # otherwise read as "every job was removed elsewhere" and empty the
            # table. The next good read takes whatever really changed.
            return JobsReload()
        records = payload.get("jobs")
        if not isinstance(records, list) or any(
            not isinstance(raw, dict) or not isinstance(raw.get("id"), str) or not raw["id"]
            for raw in records
        ):
            logging.warning("Job Manager: malformed job list; keeping the current jobs")
            return JobsReload()
        # A second read can fail or see a different document after validation,
        # turning an unreadable file into apparent removals of every live job.
        disk_jobs = [Job.from_dict(raw) for raw in records]
        added = updated = removed = 0
        on_disk = set()
        for job in disk_jobs:
            if not job.id or job.id in self._forgotten:
                continue
            on_disk.add(job.id)
            mine = self.jobs.get(job.id)
            if mine is None:
                self.jobs[job.id] = job
                added += 1
            elif mine.state in INTERRUPTED_STATES:
                continue
            elif job.updated_at > mine.updated_at:
                self.jobs[job.id] = job
                updated += 1
        for job_id in [j for j in self.jobs if j not in on_disk]:
            # Not ours to keep: the other instance removed, cleared or archived
            # it. Except one we are still transferring -- add_job() writes before
            # the worker starts, so absence there would be the other instance
            # having removed it mid-upload, and dropping it would strand the
            # thread's own job record.
            if self.jobs[job_id].state in INTERRUPTED_STATES:
                continue
            del self.jobs[job_id]
            removed += 1
        if added or updated or removed:
            self.invalidate_chains()
        assign_job_numbers(list(self.jobs.values()))
        # Keep a dirty job's previous baseline so a later save still knows
        # which fields this window changed, rather than claiming disk's edits.
        baseline = self._baselines.setdefault(self.jobs_path, {})
        for raw in records:
            current = self.jobs.get(raw["id"])
            if current is not None and current.to_dict() == Job.from_dict(raw).to_dict():
                baseline[current.id] = current.to_dict()
        return JobsReload(added, updated, removed)

    def _read_jobs(self, path: str, default):
        if not job_database.is_database(path):
            return read_json(path, default)
        if not os.path.exists(path):
            return default
        try:
            return job_database.read_document(path)
        except OSError:
            logging.exception("Job Manager: could not read job database %s", path)
            return default

    def _remember_jobs(self) -> None:
        self._baselines[self.jobs_path] = {key: job.to_dict() for key, job in self.jobs.items()}
        if os.path.exists(self.jobs_path):
            self._opened_job_paths.add(self.jobs_path)

    @staticmethod
    def _write_jobs(path: str, document: dict) -> None:
        if job_database.is_database(path):
            job_database.write_document(path, document)
        else:
            atomic_write_json(path, document)

    def _resolve_interrupted(self) -> int:
        """Settle any job left mid-transfer by a previous session."""
        from .instances import live_instances

        # A second window opening the shared list (a DB or a legacy JSON one)
        # is not evidence that the process uploading/downloading crashed.
        # Defer recovery while any other local tracker is still alive.
        if live_instances(self.directory):
            return 0
        stranded = [job for job in self.jobs.values() if resolve_interrupted(job)]
        for job in stranded:
            logging.info(
                "Job Manager: %s was interrupted mid-transfer; recorded as %s", job.name, job.state
            )
        return len(stranded)

    @staticmethod
    def _stat_key(path: str):
        """Enough of a file's identity to notice it being rewritten elsewhere."""
        try:
            info = os.stat(path)
        except OSError:
            return None
        return (info.st_mtime_ns, info.st_size)

    def _write_if_changed(self, path: str, document: Dict[str, Any], slot: str) -> bool:
        """Write ``document`` only when it differs from what is already there.

        Avoids a temp-file+fsync+rename on every keystroke in a text field.
        The file's mtime/size are remembered too, so an external change (another
        window, or truncation) forces a rewrite instead of being assumed unchanged.
        """
        serialised = json.dumps(document, indent=2, ensure_ascii=False, sort_keys=True)
        previous = self._written.get(slot)
        if previous is not None and previous == (serialised, self._stat_key(path)):
            return False
        atomic_write_json(path, document)
        self._written[slot] = (serialised, self._stat_key(path))
        return True

    def save_settings(self) -> None:
        self._write_if_changed(
            self.settings_path,
            {
                "version": 1,
                "prefs": self.prefs,
                "hosts": [h.to_dict() for h in self.hosts.values()],
                "presets": [p.to_dict() for p in self.presets.values()],
            },
            "settings",
        )

    def save_jobs(self) -> None:
        self.invalidate_chains()
        document = self._document(archived=False)
        if self.jobs_path in self._opened_job_paths and not os.path.exists(self.jobs_path):
            raise OSError("The job list was moved or converted elsewhere. Reopen the current list.")
        if job_database.is_database(self.jobs_path):
            saved = job_database.save_changes(
                self.jobs_path, document, self._baselines.get(self.jobs_path, {}), self._forgotten
            )
            baseline = self._baselines.setdefault(self.jobs_path, {})
            for identifier, job in self.jobs.items():
                raw = saved.get(identifier)
                if raw is not None:
                    baseline[identifier] = deepcopy(raw)
                    if job.state not in INTERRUPTED_STATES:
                        job.__dict__.update(Job.from_dict(raw).__dict__)
            self._opened_job_paths.add(self.jobs_path)
            return
        document["jobs"] = self._merged_jobs(document["jobs"])
        # Number the merged list too: another instance can have added jobs
        # that are not yet in this window's in-memory store.
        merged = [Job.from_dict(raw) for raw in document["jobs"]]
        assign_job_numbers(merged)
        document["jobs"] = [
            dict(raw, number=job.number) for raw, job in zip(document["jobs"], merged)
        ]
        self._write_if_changed(self.jobs_path, document, "jobs:" + self.jobs_path)
        self._remember_jobs()

    def _merged_jobs(self, mine: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Ours, plus any job on disk that this session has never heard of.

        Two MoleditPy windows each hold the whole list in memory; without this,
        the second to save overwrote the first's jobs entirely. Ours win where
        both know a job. ``_forgotten`` keeps a deliberate removal removed.
        """
        disk = read_json(self.jobs_path, {}) or {}
        if not isinstance(disk, dict):
            disk = {}
        known = {raw.get("id") for raw in mine if isinstance(raw, dict)}
        extra = [
            raw
            for raw in _records(disk, "jobs")
            if isinstance(raw, dict)
            and isinstance(raw.get("id"), str)
            and raw["id"]
            and raw["id"] not in known
            and raw["id"] not in self._forgotten
        ]
        return mine + extra if extra else mine

    def _document(self, archived: bool, when: Optional[float] = None) -> Dict[str, Any]:
        """One job-list file.

        ``archived``/``reconstructed`` travel in the file itself, not inferred
        from location, so both stay true after the file is moved or reopened.
        """
        document: Dict[str, Any] = {
            "version": JOB_LIST_VERSION,
            "archived": bool(archived),
            "reconstructed": bool(self.reconstructed),
            "jobs": [j.to_dict() for j in self.job_list()],
        }
        if archived:
            document["archived_at"] = _stamp(when or time.time())
        return document

    # --- hosts --------------------------------------------------------------

    def add_host(self, host: HostProfile) -> HostProfile:
        self.hosts[host.id] = host
        self.save_settings()
        return host

    def remove_host(self, host_id: str) -> None:
        self.hosts.pop(host_id, None)
        order = self.prefs.get("host_order")
        if isinstance(order, list) and host_id in order:
            self.prefs["host_order"] = [i for i in order if i != host_id]
        for preset_id in [p.id for p in self.presets.values() if p.host_id == host_id]:
            self.presets.pop(preset_id, None)
        # What belonged to the host goes with it: a template or default for a
        # host that no longer exists could never be offered again.
        templates = self.prefs.get("command_templates")
        if isinstance(templates, list):
            self.prefs["command_templates"] = [
                t for t in templates if not (isinstance(t, dict) and t.get("host_id") == host_id)
            ]
        for key in ("host_default_commands", "last_presets", "default_presets"):
            stored = self.prefs.get(key)
            if isinstance(stored, dict) and host_id in stored:
                self.prefs[key] = {k: v for k, v in stored.items() if k != host_id}
        self.save_settings()

    def host_for_local_path(self, path: str, prefer_id: str = "") -> Optional[HostProfile]:
        """The enabled host whose local mirror holds ``path``, if any.

        The most specific wins (e.g. ``/mnt/hpc`` over ``/mnt``). Between
        mirrors of the same directory -- one cluster set up as a profile per
        queue, or a login node and its scheduler -- ``prefer_id`` wins if it is
        one of them, then the host most recently submitted to. List order
        decided that before, so saving a file there switched the wizard away
        from the machine the user had just been submitting to, onto whichever
        profile sorted first by name.
        """
        matches = [host for host in self.host_list() if host.enabled and host.owns_local_path(path)]
        if not matches:
            return None
        # local_root(), not equal_path: a local host's root is its own
        # remote_root and has no equal_path, which measured as the length of
        # the working directory and could outrank a deeper mirror.
        depth = {host.id: len(os.path.abspath(host.local_root())) for host in matches}
        deepest = max(depth.values())
        tied = [host for host in matches if depth[host.id] == deepest]
        for host in tied:
            if prefer_id and host.id == prefer_id:
                return host
        last_used = self._last_submitted()
        # max() keeps the first of equals, so with no history list order stands.
        return max(tied, key=lambda host: last_used.get(host.id, 0.0))

    def _last_submitted(self) -> Dict[str, float]:
        """When each host was last submitted to, by its jobs."""
        last_used: Dict[str, float] = {}
        for job in self.jobs.values():
            when = job.submitted_at or job.updated_at or 0.0
            if when > last_used.get(job.host_id, 0.0):
                last_used[job.host_id] = when
        return last_used

    def mirrored_hosts(self) -> List[HostProfile]:
        """Enabled hosts that have a local mirror (``equal_path``) configured,
        the one most recently submitted to first."""
        last_used = self._last_submitted()
        candidates = [
            host for host in self.host_list() if host.enabled and (host.equal_path or "").strip()
        ]
        return sorted(candidates, key=lambda h: -last_used.get(h.id, 0.0))

    def preferred_mirrored_host(self, remembered_id: str = "") -> Optional[HostProfile]:
        """The mirrored host a handoff from another plugin should open on.

        A file from an input generator usually lands outside any mirror, so
        :meth:`host_for_local_path` finds nothing; a mirrored host is the
        better default than the last-used one, which may have no mirror.
        ``remembered_id`` wins if it's itself mirrored -- the user's own habit
        beats this ordering.
        """
        candidates = self.mirrored_hosts()
        if not candidates:
            return None
        for host in candidates:
            if host.id == remembered_id:
                return host
        return candidates[0]

    def host_list(self) -> List[HostProfile]:
        """Hosts in the user's chosen order; unordered ones alphabetically after."""
        order = self.prefs.get("host_order")
        position = {}
        if isinstance(order, list):
            for index, host_id in enumerate(order):
                if isinstance(host_id, str) and host_id not in position:
                    position[host_id] = index
        unplaced = len(position)
        return sorted(
            self.hosts.values(),
            key=lambda h: (position.get(h.id, unplaced), h.name.lower()),
        )

    def move_host(self, host_id: str, offset: int) -> bool:
        """Move a host ``offset`` places up (negative) or down the list.

        The whole current order is written, so hosts that were only ever
        placed alphabetically are pinned where they were seen. Returns False
        when the host is unknown or already at that end.
        """
        ids = [host.id for host in self.host_list()]
        if host_id not in ids:
            return False
        index = ids.index(host_id)
        target = max(0, min(len(ids) - 1, index + offset))
        if target == index:
            return False
        ids.insert(target, ids.pop(index))
        self.prefs["host_order"] = ids
        self.save_settings()
        return True

    # --- presets ------------------------------------------------------------

    def add_preset(self, preset: SubmitPreset) -> SubmitPreset:
        self.presets[preset.id] = preset
        self.save_settings()
        return preset

    def remove_preset(self, preset_id: str) -> None:
        self.presets.pop(preset_id, None)
        self.save_settings()

    def presets_for_host(self, host_id: str) -> List[SubmitPreset]:
        return sorted(
            (p for p in self.presets.values() if p.host_id == host_id),
            key=lambda p: p.name.lower(),
        )

    # --- jobs ---------------------------------------------------------------

    def add_job(self, job: Job) -> Job:
        self.jobs[job.id] = job
        self.invalidate_chains()
        self.save_jobs()
        return job

    def adopt_jobs(self, jobs: List[Job]) -> int:
        """Add jobs found on a host that this list does not track yet.

        Checked again here, on the GUI thread: the list may have taken the
        same job in -- from a reload, or another lookup -- while the host was
        being asked.
        """
        tracked = {(j.host_id, j.remote_job_id) for j in self.jobs.values() if j.remote_job_id}
        added = 0
        for job in jobs:
            if job.id in self.jobs or (job.host_id, job.remote_job_id) in tracked:
                continue
            self.jobs[job.id] = job
            tracked.add((job.host_id, job.remote_job_id))
            added += 1
        if added:
            self.invalidate_chains()
            self.save_jobs()
        return added

    def remove_job(self, job_id: str) -> None:
        self.jobs.pop(job_id, None)
        self.invalidate_chains()
        self._forgotten.add(job_id)
        self.save_jobs()

    def job_list(self) -> List[Job]:
        assign_job_numbers(list(self.jobs.values()))
        return sorted(
            self.jobs.values(), key=lambda j: j.submitted_at or j.updated_at, reverse=True
        )

    def active_jobs(self) -> List[Job]:
        return [j for j in self.jobs.values() if j.is_active]

    def chain_tail(self, host_id: str) -> Optional[Job]:
        """The job a new one should queue behind on this host, if any.

        The tail of the chain: appending to the newest active job makes
        successive submissions line up instead of all starting at once.
        """
        return DependencyGraph(self.jobs).chain_tail(host_id)

    def forced_tail(self, host_id: str) -> Optional[Job]:
        """Last runnable forced job, including a submission still uploading."""
        return DependencyGraph(self.jobs).forced_tail(host_id)

    def runnable_jobs(self, host_id: str) -> List[Job]:
        """Active jobs on this host that are still going to run."""
        return DependencyGraph(self.jobs).runnable_jobs(host_id)

    def chain_lanes(self, host_id: str) -> List[List[Job]]:
        """The chains currently in flight on this host, oldest job first.

        A "lane" is one dependency chain; with nothing else to serialise them,
        the lane count is what a slot limit counts.
        """
        return DependencyGraph(self.jobs).chain_lanes(host_id)

    def free_slot(self, host_id: str, limit: int) -> bool:
        """True when a job submitted now would start straight away."""
        return DependencyGraph(self.jobs).free_slot(host_id, limit)

    def chain_lane_tail(self, host_id: str, limit: int) -> Optional[Job]:
        """What a new job should queue behind to respect a slot limit.

        None means "start now" (no limit, or a free lane). Otherwise joins the
        *shortest* lane, so submissions balance across lanes rather than piling
        onto one chain.
        """
        return DependencyGraph(self.jobs).chain_lane_tail(host_id, limit)

    def chain_blocker(self, job: Job) -> Optional[Job]:
        """The dead job that will stop ``job`` ever starting, if any.

        Under ``afterok`` a failed/cancelled predecessor leaves everything
        behind it PENDING forever. The whole chain is walked, not just the
        immediate predecessor: in A(failed) <- B <- C, C is exactly as dead as
        B (bug once had it counting as a live lane, holding a slot forever).
        ``chain_any`` is read at the link that meets the failure: a job behind
        one that *ended* badly is released, one behind a job that never starts
        is not.
        """
        return DependencyGraph(self.jobs).chain_blocker(job)

    def blocked_ids(self) -> frozenset:
        """Ids of every active job that will never start. Cached.

        :meth:`chain_blocker` is not cheap, and the table calls it twice per
        visible row per repaint. Computing once per actual change instead.
        Invalidated by :meth:`invalidate_chains`, which every write goes through.
        """
        if self._blocked_key != self._revision:
            self._blocked_key = self._revision
            self._blocked = frozenset(
                job.id for job in self.jobs.values() if self.chain_blocker(job) is not None
            )
        return self._blocked

    def invalidate_chains(self) -> None:
        """Drop the cached chain analysis; the next reader recomputes it."""
        self._revision += 1

    def dependents_of(self, job_id: str, recursive: bool = False) -> List[Job]:
        """Every job chained behind this one. ``recursive`` follows to the end."""
        return DependencyGraph(self.jobs).dependents_of(job_id, recursive)

    def active_jobs_by_host(self) -> Dict[str, List[Job]]:
        grouped: Dict[str, List[Job]] = {}
        for job in self.active_jobs():
            grouped.setdefault(job.host_id, []).append(job)
        return grouped

    # --- archiving and export -----------------------------------------------

    def archive_dir(self) -> str:
        """Where cleared job lists are kept: ``<data dir>/archived``."""
        return os.path.join(self.directory, ARCHIVE_DIRNAME)

    def _in_archive(self, path: str) -> bool:
        return os.path.normcase(os.path.abspath(os.path.dirname(path))) == os.path.normcase(
            os.path.abspath(self.archive_dir())
        ) and os.path.basename(path).startswith(ARCHIVE_PREFIX)

    def can_convert_jobs(self) -> bool:
        return (
            not job_database.is_database(self.jobs_path)
            and os.path.isfile(self.jobs_path)
            and not self.read_job_flags(self.jobs_path)["archived"]
        )

    def convert_jobs(self) -> Tuple[str, str]:
        """Explicitly convert the live legacy list, preserving its original bytes.

        No load/reload path calls this. Other windows must leave the legacy list
        before conversion; subsequent saves to a moved list are refused.
        """
        if not self.can_convert_jobs():
            raise OSError("The current list is not a convertible legacy job list")
        if any(job.state in INTERRUPTED_STATES for job in self.jobs.values()):
            raise OSError("Wait for uploads and downloads to finish before converting")
        source = self.jobs_path
        with open(source, "rb") as handle:
            original = handle.read()
        try:
            payload = json.loads(original)
            records = payload["jobs"]
            if not isinstance(records, list) or any(
                not isinstance(raw, dict) or not isinstance(raw.get("id"), str) or not raw["id"]
                for raw in records
            ):
                raise ValueError("Invalid jobs collection")
            if len({raw["id"] for raw in records}) != len(records):
                raise ValueError("Duplicate job IDs")
        except (ValueError, TypeError, KeyError) as exc:
            raise OSError("Could not read the legacy job list; no files were converted") from exc
        disk = {raw["id"]: raw for raw in records if raw["id"] not in self._forgotten}
        for job in self.jobs.values():
            theirs = disk.get(job.id)
            if theirs is None or job.updated_at >= Job.from_dict(theirs).updated_at:
                disk[job.id] = job.to_dict()
        jobs = [Job.from_dict(raw) for raw in disk.values()]
        assign_job_numbers(jobs)
        document = {
            "version": JOB_LIST_VERSION,
            "archived": False,
            "reconstructed": self.reconstructed,
            "jobs": [job.to_dict() for job in jobs],
        }
        target = os.path.splitext(source)[0] + JOB_EXTENSION
        if os.path.exists(target):
            raise FileExistsError(f"Already exists: {target}. Use Save As to choose another name.")
        with tempfile.TemporaryDirectory(prefix=".convert-", dir=os.path.dirname(source)) as work:
            candidate = os.path.join(work, "converted" + JOB_EXTENSION)
            job_database.write_document(candidate, document, exclusive=True)
            if job_database.read_document(candidate) != document:
                raise OSError("Converted database verification failed; the old file is unchanged")
            stamp = time.strftime("%Y%m%d_%H%M%S")
            extension = os.path.splitext(source)[1]
            os.makedirs(self.archive_dir(), mode=0o700, exist_ok=True)
            suffix = 0
            while True:
                extra = f"_{suffix}" if suffix else ""
                archive = os.path.join(self.archive_dir(), f"jobs_{stamp}_legacy{extra}{extension}")
                try:
                    descriptor = os.open(archive, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    break
                except FileExistsError:
                    suffix += 1
            try:
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(original)
                    handle.flush()
                    os.fsync(handle.fileno())
            except OSError:
                os.unlink(archive)  # A partial backup must not look like an archive.
                raise
            with open(source, "rb") as handle:
                if handle.read() != original:
                    raise OSError("The legacy list changed during conversion; reopen it and retry")
            # Publish only after verification and a durable backup. A competing
            # conversion cannot overwrite a DB somebody has already opened.
            job_database.install_new_file(candidate, target)
            os.unlink(source)
        was_default = self.using_default_jobs_file()
        if was_default:
            self.default_jobs_path = target
        self.use_jobs_file(target)
        return target, archive

    def archive_jobs(self, when: Optional[float] = None) -> str:
        """Write the current list to ``archived/jobs_<date>.pmejdb``; returns its path.

        Clearing the table must not lose the record -- a job's remote
        directory is often the only way back to results still on the cluster.
        """
        stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(when or time.time()))
        directory = self.archive_dir()
        target = os.path.join(directory, f"{ARCHIVE_PREFIX}{stamp}{JOB_EXTENSION}")
        suffix = 2
        while os.path.exists(target):
            target = os.path.join(directory, f"{ARCHIVE_PREFIX}{stamp}_{suffix}{JOB_EXTENSION}")
            suffix += 1
        self._write_jobs(target, self._document(archived=True, when=when))
        return target

    def _refuse_mid_transfer(self, action: str) -> None:
        # A worker finishing after the list changed under it drops its result,
        # and the next load of the old list settles its record as FAILED.
        if any(job.state in INTERRUPTED_STATES for job in self.jobs.values()):
            raise OSError(f"Wait for uploads and downloads to finish before {action}")

    def clear_jobs(self, when: Optional[float] = None) -> Tuple[str, int]:
        """Archive the list, then empty it. Returns (archive path, count)."""
        self._refuse_mid_transfer("clearing the job list")
        count = len(self.jobs)
        archived = self.archive_jobs(when)
        self._forgotten.update(self.jobs)
        self.jobs = {}
        self.invalidate_chains()
        self.save_jobs()
        return archived, count

    def archived_files(self) -> List[str]:
        """Every archived list, newest first."""
        directory = self.archive_dir()
        if not os.path.isdir(directory):
            return []
        names = [
            os.path.join(directory, name)
            for name in os.listdir(directory)
            # .json too: archives written before the extension existed.
            if name.startswith(ARCHIVE_PREFIX) and name.endswith((*JOB_EXTENSIONS, ".json"))
        ]
        return sorted(names, reverse=True)

    def read_job_list(self, path: str) -> Tuple[List[Job], bool]:
        """Read a job list file. Returns (jobs, archived).

        ``archived`` decides how the caller shows it: an archived job's queue id
        is stale, so offering to cancel or resubmit it would not work.
        """
        payload = self._read_jobs(path, {}) or {}
        if not isinstance(payload, dict):
            return [], False
        jobs = [Job.from_dict(raw) for raw in _records(payload, "jobs") if isinstance(raw, dict)]
        assign_job_numbers(jobs)
        return jobs, bool(payload.get("archived", False) or self._in_archive(path))

    def write_job_list(self, path: str, jobs: List[Job], reconstructed: bool = False) -> str:
        """Write ``jobs`` to ``path`` as a job list that can be opened again."""
        assign_job_numbers(jobs)
        self._write_jobs(
            path,
            {
                "version": JOB_LIST_VERSION,
                "archived": False,
                "reconstructed": bool(reconstructed),
                "jobs": [job.to_dict() for job in jobs],
            },
        )
        return path

    def read_job_flags(self, path: str) -> Dict[str, bool]:
        """The two flags a job list carries about itself."""
        payload = self._read_jobs(path, {}) or {}
        if not isinstance(payload, dict):
            return {"archived": False, "reconstructed": False}
        return {
            "archived": bool(payload.get("archived", False) or self._in_archive(path)),
            "reconstructed": bool(payload.get("reconstructed", False)),
        }

    def use_jobs_file(self, path: str) -> int:
        """Make ``path`` the live job list. Returns how many jobs it holds.

        Switches to it rather than merging, for this session only -- the next
        start returns to the default list. Pass an empty path to switch back.
        """
        self._refuse_mid_transfer("switching the job list")
        target = os.path.abspath(os.path.expanduser(path)) if path else ""
        self.jobs_path = target or self.default_jobs_path
        # Never assumed: switching back to default must clear the flag too.
        self.reconstructed = (
            self.read_job_flags(self.jobs_path)["reconstructed"] if target else False
        )
        jobs, _archived = self.read_job_list(self.jobs_path)
        self.jobs = {job.id: job for job in jobs}
        self._remember_jobs()
        self.invalidate_chains()
        # Applied to the list being left, not this one -- else a removal here
        # would silently drop a job from the file just opened.
        self._forgotten = set()
        self._resolve_interrupted()
        return len(self.jobs)

    def using_default_jobs_file(self) -> bool:
        return os.path.normcase(os.path.abspath(self.jobs_path)) == os.path.normcase(
            os.path.abspath(self.default_jobs_path)
        )

    def export_jobs(self, path: str, as_csv: bool = False) -> str:
        """Save a portable SQLite/legacy JSON snapshot, or export CSV."""
        try:
            same_file = os.path.samefile(path, self.jobs_path)
        except OSError:
            same_file = os.path.normcase(os.path.abspath(path)) == os.path.normcase(
                os.path.abspath(self.jobs_path)
            )
        if same_file:
            self.save_jobs()
            return path
        if as_csv or os.path.splitext(path)[1].lower() == ".csv":
            self.export_jobs_csv(path)
        elif job_database.is_database(path):
            self._write_jobs(path, self._document(archived=False))
        else:
            self.export_jobs_json(path)
        return path

    def export_jobs_json(self, path: str) -> None:
        """The raw records, exactly as the live list holds them.

        Not flagged archived: it's a copy of working data, still trackable.
        """
        atomic_write_json(path, self._document(archived=False))

    def export_jobs_csv(self, path: str) -> None:
        """One row per job, timestamps rendered as local ISO strings."""
        directory = os.path.dirname(os.path.abspath(path)) or "."
        os.makedirs(directory, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(EXPORT_COLUMNS)
            for job in self.job_list():
                writer.writerow(
                    [
                        csv_safe(job.id),
                        csv_safe(job.name),
                        csv_safe(job.host_name),
                        csv_safe(job.scheduler),
                        csv_safe(job.remote_job_id),
                        csv_safe(job.state),
                        "" if job.rc is None else job.rc,
                        _stamp(job.submitted_at),
                        _stamp(job.started_at),
                        _stamp(job.finished_at),
                        round(job.elapsed(), 1),
                        csv_safe(job.remote_dir),
                        csv_safe(job.local_dir),
                        "yes" if job.downloaded else "no",
                        csv_safe((job.command or "").replace("\n", " ").strip()),
                        csv_safe((job.last_error or "").replace("\n", " ").strip()),
                        csv_safe((job.note or "").replace("\n", " ").strip()),
                    ]
                )

    def prune(self, days: Optional[int] = None) -> int:
        """Drop terminal jobs older than ``days``. Returns the number removed."""
        limit_days = self.prefs.get("prune_days", DEFAULT_PRUNE_DAYS) if days is None else days
        if not limit_days or limit_days <= 0:
            return 0
        cutoff = time.time() - float(limit_days) * 86400.0
        stale = [
            job.id
            for job in self.jobs.values()
            if job.state in TERMINAL_STATES and (job.finished_at or job.updated_at) < cutoff
        ]
        for job_id in stale:
            self.jobs.pop(job_id, None)
            self._forgotten.add(job_id)
        if stale:
            self.save_jobs()
        return len(stale)

    # --- prefs --------------------------------------------------------------

    def get_pref(self, key: str, default: Any = None) -> Any:
        return self.prefs.get(key, DEFAULT_PREFS.get(key, default))

    def set_pref(self, key: str, value: Any) -> None:
        """Remember a preference. Writing is skipped when nothing changed."""
        if key in self.prefs and self.prefs[key] == value:
            return
        self.prefs[key] = value
        self.save_settings()

    # --- user command templates ---------------------------------------------

    def user_templates(self, host_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """The user's own command templates, preserving all stored fields.

        Returns dicts with at least ``"label"`` and ``"command"``, plus
        ``"fetch_globs"`` and ``"host_id"`` where set. A template without a
        ``host_id`` is for every host. With ``host_id`` given, only what that
        host can use: its own templates first, then the ones for every host.
        """
        raw = self.get_pref("command_templates", []) or []
        result = []
        for item in raw:
            if not isinstance(item, dict) or not item.get("label"):
                continue
            entry: Dict[str, Any] = {
                "label": str(item.get("label", "")),
                "command": str(item.get("command", "")),
            }
            if item.get("fetch_globs"):
                entry["fetch_globs"] = list(item["fetch_globs"])
            if item.get("host_id"):
                entry["host_id"] = str(item["host_id"])
            result.append(entry)
        if host_id is None:
            return result
        own = [t for t in result if host_id and t.get("host_id") == host_id]
        shared = [t for t in result if not t.get("host_id")]
        return own + shared

    def default_command_for(self, extension: str, host_id: str = "") -> Dict[str, Any]:
        """What this user runs for that input extension, or an empty dict.

        The host's own default first, then the one for every host; a host's
        entry carries ``"host_id"`` so the caller can say where it came from.
        """
        extension = (extension or "").lower()
        if host_id:
            per_host = self.get_pref("host_default_commands", {}) or {}
            entry = (per_host.get(host_id) or {}).get(extension)
            if isinstance(entry, dict) and entry.get("command"):
                return {**entry, "host_id": host_id}
        stored = self.get_pref("default_commands", {}) or {}
        return dict(stored.get(extension, {}))

    def host_default_commands(self) -> Dict[str, Dict[str, Dict[str, Any]]]:
        """Per-host defaults: ``{host_id: {".inp": {"command": ...}}}``."""
        stored = self.get_pref("host_default_commands", {}) or {}
        return {
            host_id: {ext: dict(entry) for ext, entry in entries.items() if isinstance(entry, dict)}
            for host_id, entries in stored.items()
            if isinstance(entries, dict)
        }

    def set_default_command(
        self,
        extension: str,
        command: str,
        fetch_globs: Optional[List[str]] = None,
        host_id: str = "",
    ) -> None:
        """Remember a command for an extension; empty command forgets it.

        With ``host_id`` it is that host's default, used ahead of the one for
        every host -- the same program lives at a different path on each.
        """
        extension = (extension or "").lower()
        if not extension:
            return
        entry: Dict[str, Any] = {"command": command}
        if fetch_globs:
            entry["fetch_globs"] = list(fetch_globs)
        forget = not (command or "").strip()
        if host_id:
            stored = self.host_default_commands()
            entries = stored.setdefault(host_id, {})
            if forget:
                entries.pop(extension, None)
            else:
                entries[extension] = entry
            if not entries:
                stored.pop(host_id, None)
            self.set_pref("host_default_commands", stored)
            return
        stored = dict(self.get_pref("default_commands", {}) or {})
        if forget:
            stored.pop(extension, None)
        else:
            stored[extension] = entry
        self.set_pref("default_commands", stored)

    def add_user_template(
        self,
        label: str,
        command: str,
        fetch_globs: Optional[List[str]] = None,
        host_id: str = "",
    ) -> None:
        """Save (or replace) one template. Persisted in settings.json.

        Fetch patterns travel with the command -- both describe the same
        program. A label is unique per host, so "ORCA" can be saved once for
        every host and again for the one where it lives somewhere else.
        """
        label = (label or "").strip()
        if not label:
            return
        templates = [
            t
            for t in self.user_templates()
            if not (t["label"] == label and t.get("host_id", "") == (host_id or ""))
        ]
        entry: Dict[str, Any] = {"label": label, "command": command or ""}
        if fetch_globs:
            entry["fetch_globs"] = list(fetch_globs)
        if host_id:
            entry["host_id"] = host_id
        templates.append(entry)
        self.set_pref(
            "command_templates",
            sorted(templates, key=lambda t: (t["label"].lower(), t.get("host_id", ""))),
        )

    def remove_user_template(self, label: str, host_id: str = "") -> None:
        self.set_pref(
            "command_templates",
            [
                t
                for t in self.user_templates()
                if not (t["label"] == label and t.get("host_id", "") == (host_id or ""))
            ],
        )

    # --- presets a new submission starts from ---------------------------------

    def remembered_preset(self, host_id: str) -> Optional[SubmitPreset]:
        """The preset Settings says a new submission to this host opens on.

        None for the default, an empty form; otherwise the host's starred
        preset, or the one last submitted with -- whichever Settings picked.
        """
        mode = self.get_pref("submit_start_from", "default")
        key = {"last": "last_presets", "default": "default_presets"}.get(mode)
        if not key or not host_id:
            return None
        preset = self.presets.get((self.get_pref(key, {}) or {}).get(host_id, ""))
        return preset if preset is not None and preset.host_id == host_id else None

    def default_preset_id(self, host_id: str) -> str:
        return str((self.get_pref("default_presets", {}) or {}).get(host_id, "") or "")

    def set_default_preset(self, host_id: str, preset_id: str) -> None:
        """Star a preset for its host; an empty id clears the star."""
        stored = dict(self.get_pref("default_presets", {}) or {})
        if preset_id:
            stored[host_id] = preset_id
        else:
            stored.pop(host_id, None)
        self.set_pref("default_presets", stored)

    def note_preset_used(self, host_id: str, preset_id: str) -> None:
        """Remember the preset a submission to this host was made with."""
        stored = dict(self.get_pref("last_presets", {}) or {})
        if preset_id:
            stored[host_id] = preset_id
        else:
            stored.pop(host_id, None)
        if stored != (self.get_pref("last_presets", {}) or {}):
            self.set_pref("last_presets", stored)

    def download_root(self) -> str:
        configured = str(self.get_pref("download_root", "") or "").strip()
        return os.path.expanduser(configured) if configured else default_download_root()

    def cache_dir(self, job_id: str, create: bool = False) -> str:
        """Where one job's fetched-to-open files are kept."""
        if create:
            return ensure_work_dir(CACHE_DIRNAME, job_id, self.directory)
        return work_path(CACHE_DIRNAME, job_id, self.directory)

    @property
    def poll_interval(self) -> int:
        """Effective poll interval, clamped to the permitted range."""
        try:
            value = int(self.get_pref("poll_interval", DEFAULT_POLL_INTERVAL))
        except (TypeError, ValueError, OverflowError):
            value = DEFAULT_POLL_INTERVAL
        return max(MIN_POLL_INTERVAL, min(MAX_POLL_INTERVAL, value))

    def poll_interval_for(self, host_id: str) -> int:
        """Seconds between status polls of one host: its own override if it
        has one, else the global interval, clamped to the same range."""
        host = self.hosts.get(host_id)
        override = int(host.poll_interval or 0) if host is not None else 0
        if override <= 0:
            return self.poll_interval
        return max(MIN_POLL_INTERVAL, min(MAX_POLL_INTERVAL, override))

    @property
    def poll_interval_is_aggressive(self) -> bool:
        """True when the interval is fast enough to be worth warning about."""
        return self.poll_interval < RECOMMENDED_MIN_POLL_INTERVAL
