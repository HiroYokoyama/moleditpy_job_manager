"""Data model for hosts, submit presets and tracked jobs.

Pure Python: no Qt, no RDKit, no network. Everything here must stay importable
with nothing but the standard library so the headless test suite (and CI, which
installs only pytest) can exercise it directly.
"""

from __future__ import annotations

import math
import ntpath
import os
import posixpath
import re
import time
import uuid
from dataclasses import MISSING, asdict, dataclass, field, fields
from typing import Any, Dict, List, Optional

# --- Canonical job states -------------------------------------------------
# Kept as plain strings so they round-trip through JSON without a codec.

STATE_NEW = "NEW"
STATE_UPLOADING = "UPLOADING"
STATE_SUBMITTED = "SUBMITTED"
STATE_PENDING = "PENDING"
STATE_HELD = "HELD"
STATE_RUNNING = "RUNNING"
STATE_COMPLETING = "COMPLETING"
STATE_DOWNLOADING = "DOWNLOADING"
STATE_DONE = "DONE"
STATE_FAILED = "FAILED"
STATE_CANCELLED = "CANCELLED"
STATE_LOST = "LOST"
#: Legacy display spelling, retained for callers; the UI now uses STATE_HELD.
#: A chained job whose predecessor has not finished. The wrapper
#: is alive and waiting, so the queue reports it running -- but "RUNNING" would
#: tell the user their calculation had started when it has not.
STATE_QUEUED = "QUEUED"
#: Display only: a chained job whose predecessor failed, under a dependency the
#: queue will now never satisfy. SLURM and PBS leave it sitting in the queue
#: looking PENDING for ever, which reads as "any minute now" and is the exact
#: opposite of the truth.
STATE_BLOCKED = "BLOCKED"

ALL_STATES = (
    STATE_NEW,
    STATE_UPLOADING,
    STATE_SUBMITTED,
    STATE_PENDING,
    STATE_HELD,
    STATE_RUNNING,
    STATE_COMPLETING,
    STATE_DOWNLOADING,
    STATE_DONE,
    STATE_FAILED,
    STATE_CANCELLED,
    STATE_LOST,
)

#: States for which the poller still needs to contact the host.
ACTIVE_STATES = frozenset(
    {
        STATE_SUBMITTED,
        STATE_PENDING,
        STATE_HELD,
        STATE_RUNNING,
        STATE_COMPLETING,
    }
)

#: States that will never change again on their own.
TERMINAL_STATES = frozenset({STATE_DONE, STATE_FAILED, STATE_CANCELLED, STATE_LOST})

BACKEND_JOB_SERVER = "job_server"
BACKEND_OPENSSH = "openssh"
BACKEND_PARAMIKO = "paramiko"
#: This machine, no SSH at all.
BACKEND_LOCAL = "local"
#: This machine as well, but inside a WSL distribution: a Linux filesystem, a
#: Linux program and a real bash, reached through ``wsl.exe`` rather than over
#: a network. Separate from ``local`` because nothing about it is a Windows
#: path -- the job directory, the command and the outputs are all Linux side,
#: and every file that crosses has to be translated.
BACKEND_WSL = "wsl"

SCHEDULER_SLURM = "slurm"
SCHEDULER_PBS = "pbs"
SCHEDULER_SGE = "sge"
SCHEDULER_SHELL = "shell"
#: Native Windows: PowerShell wrapper, no POSIX shell needed.
SCHEDULER_WINDOWS = "windows"

#: Read before every command on a host with ``load_profile`` set, in the order a
#: login shell reads them. Each is tested first so a missing file is not an
#: error, and each is allowed to fail: a dotfile that ends non-zero (a `module`
#: that warns, an `stty` on a shell with no terminal) must not become the
#: job's exit code.
#:
#: Debian's stock ~/.bashrc returns immediately for a non-interactive shell, so
#: this is not a complete substitute for a login shell -- but anything the user
#: put *above* that guard, which is where module loads usually end up, does run.
PROFILE_COMMANDS = (
    # First, or the aliases the next four lines define are read as ordinary
    # words: bash expands aliases only in an interactive shell unless told
    # otherwise, and a job script is not one. A user whose launch command is
    # `alias myorca=...` in ~/.bashrc gets "myorca: command not found" without it.
    "shopt -s expand_aliases 2>/dev/null || true",
    "[ -f /etc/profile ] && . /etc/profile || true",
    "[ -f ~/.bash_profile ] && . ~/.bash_profile || true",
    "[ -f ~/.profile ] && . ~/.profile || true",
    "[ -f ~/.bashrc ] && . ~/.bashrc || true",
)

#: How a host keeps its concurrency limit. See ``HostProfile.concurrency_mode``.
MODE_LANES = "lanes"
MODE_RUNNER = "runner"

MIN_PRIORITY = -1000
MAX_PRIORITY = 1000


def validate_priority(value: Any) -> int:
    """A helper-queue priority; larger numbers run first, zero is the default."""
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not MIN_PRIORITY <= value <= MAX_PRIORITY
    ):
        raise ValueError(f"Priority must be a whole number from {MIN_PRIORITY} to {MAX_PRIORITY}")
    return value


#: Longest job note, in characters; the same limit as a Job Server's.
NOTE_MAX = 2000


def validate_note(value: Any) -> str:
    """Free text kept with a job; empty means no note."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("A note must be text")
    if "\0" in value:
        raise ValueError("A note cannot contain a NUL character")
    if len(value) > NOTE_MAX:
        raise ValueError(f"A note can be at most {NOTE_MAX} characters")
    return value


#: Written by the generated run script; see schedulers.base.
SENTINEL_NAME = ".moleditpy_rc"
#: Touched by a chained job once its predecessor has finished and it starts
#: for real. Only chained jobs write it.
STARTED_NAME = ".moleditpy_started"

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def new_id() -> str:
    """Short opaque identifier for a host / preset / job record."""
    return uuid.uuid4().hex[:12]


def sanitize_name(name: str, fallback: str = "job") -> str:
    """Reduce a user-supplied name to characters safe in a remote path."""
    cleaned = _SAFE_NAME_RE.sub("_", (name or "").strip()).strip("._-")
    return cleaned or fallback


_NOT_GIVEN = object()


def _default_of(spec: Any) -> Any:
    if spec.default is not MISSING:
        return spec.default
    if spec.default_factory is not MISSING:
        return spec.default_factory()
    return _NOT_GIVEN


def _coerce(value: Any, default: Any) -> Any:
    """``value`` as the type ``default`` has, or :data:`_NOT_GIVEN`.

    A job list is a file that can come from anywhere, and a field of the wrong
    type does not fail here -- it fails later, somewhere unrelated: a ``null``
    timestamp made sorting the table raise, a string port reached ``int()`` on
    a worker thread. So a value that is not what the field holds is dropped
    and the field keeps its default, the same as a field that is missing.
    """
    if default is None or default is _NOT_GIVEN:
        # Only rc: an exit code or nothing.
        if value is None or (isinstance(value, int) and not isinstance(value, bool)):
            return value
        return _NOT_GIVEN
    if isinstance(default, bool):
        return value if isinstance(value, bool) else _NOT_GIVEN
    if isinstance(default, (int, float)):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return _NOT_GIVEN
        try:
            converted = type(default)(value)
        except (ValueError, OverflowError):
            return _NOT_GIVEN
        if isinstance(converted, float) and not math.isfinite(converted):
            return _NOT_GIVEN
        if isinstance(default, int) and value != converted:
            return _NOT_GIVEN
        if isinstance(default, int) and not -(2**31) <= converted < 2**31:
            return _NOT_GIVEN
        return converted
    if isinstance(default, str):
        return value if isinstance(value, str) else _NOT_GIVEN
    if isinstance(default, list):
        return (
            list(value)
            if isinstance(value, list) and all(isinstance(v, str) for v in value)
            else _NOT_GIVEN
        )
    if isinstance(default, dict):
        return dict(value) if isinstance(value, dict) else _NOT_GIVEN
    return value


def _from_dict(cls: type, data: Dict[str, Any]) -> Any:
    """Build a dataclass from a dict, ignoring unknown or malformed values.

    Forward compatibility: a jobs.json written by a newer version of the plugin
    must not crash an older one. A damaged record is treated like an empty one;
    the store decides whether to retain or skip that record.
    """
    if not isinstance(data, dict):
        data = {}
    kwargs: Dict[str, Any] = {}
    for spec in fields(cls):
        if spec.name not in data:
            continue
        if spec.name == "note_history":
            # The one list of records rather than of strings.
            raw = data[spec.name]
            if isinstance(raw, list):
                kwargs[spec.name] = [dict(entry) for entry in raw if isinstance(entry, dict)]
            continue
        value = _coerce(data[spec.name], _default_of(spec))
        if value is not _NOT_GIVEN:
            kwargs[spec.name] = value
    if cls.__name__ in ("Job", "SubmitPreset") and "priority" in kwargs:
        try:
            validate_priority(kwargs["priority"])
        except ValueError:
            kwargs["priority"] = 0
    if cls.__name__ == "Job" and kwargs.get("preset"):
        snapshot = kwargs["preset"]
        normalized = SubmitPreset.from_dict(snapshot).to_dict()
        kwargs["preset"] = {key: normalized.get(key, value) for key, value in snapshot.items()}
    if (
        cls.__name__ == "Job"
        and "fetch_globs" in data
        and _coerce(data["fetch_globs"], []) is _NOT_GIVEN
    ):
        kwargs["auto_download"] = False
        kwargs["last_error"] = "Invalid saved fetch patterns; review before downloading"
    return cls(**kwargs)


def queue_position(ahead: int) -> str:
    """How a waiting job's place in a Job Server queue reads to a person."""
    return "next in line" if ahead == 0 else f"{ahead} ahead"


@dataclass
class HostProfile:
    """Everything needed to reach one remote machine.

    No secret is ever stored here. Passwords for the paramiko backend live in
    memory for the session only.
    """

    id: str = field(default_factory=new_id)
    name: str = "cluster"
    hostname: str = ""
    username: str = ""
    port: int = 22
    backend: str = BACKEND_OPENSSH
    #: The built-in mode, which needs nothing installed on the far end. A host
    #: with a real queue is a deliberate choice; guessing SLURM for every new
    #: profile was not.
    scheduler: str = SCHEDULER_SHELL
    key_path: str = ""
    jump_host: str = ""
    remote_root: str = "~/moleditpy_jobs"
    #: Run at most this many jobs at a time here; 0 means no limit. Matters
    #: most with no queue, where nothing else stops submissions piling onto the
    #: same cores.
    max_concurrent: int = 0
    #: How that limit is kept. ``lanes`` chains submissions together and leaves
    #: nothing on the host; ``runner`` puts a small queue there instead, which
    #: can reorder, count cores and memory, and free a slot the moment a job
    #: ends.
    #:
    #: The runner is the default because it is the only one of the two that can
    #: schedule on resources at all: chained lanes fix the order at submit time
    #: and know nothing about cores or memory, so a host left on lanes ignores
    #: every limit set for it bar the job count. It only ever applies where
    #: there is no scheduler already (see :attr:`uses_remote_runner`), and it
    #: exits by itself the moment its queue is empty.
    concurrency_mode: str = MODE_RUNNER
    #: Cores the remote runner may hand out. 0 asks the machine (``nproc``),
    #: which only happens when :attr:`runner_detect` is set.
    runner_cores: int = 0
    #: Megabytes of memory the remote runner may hand out. 0 asks the machine.
    #: A second budget beside the cores, because two jobs of 90 GB on a 120 GB
    #: machine must not both start just because the cores happened to be free.
    runner_memory_mb: int = 0
    #: NVIDIA GPUs the remote runner may hand out, a third budget. 0 means the
    #: helper hands out none unless :attr:`runner_detect` lets it count them.
    runner_gpus: int = 0
    #: Let the helper read the machine's own cores and memory instead of using
    #: the two numbers above. Off for a new profile: what a shared login node
    #: reports is the whole machine, not the share you are entitled to, so the
    #: honest default is the number the user actually knows.
    runner_detect: bool = False
    #: WSL backend only: which distribution to run in. Empty means the default
    #: one, which is what ``wsl.exe`` uses with no ``-d``.
    wsl_distro: str = ""
    ssh_options: List[str] = field(default_factory=list)
    #: paramiko backend only: prompt for a password (never stored on disk).
    ask_password: bool = False
    connect_timeout: int = 10
    command_timeout: int = 60
    #: Prepended to every remote command (e.g. "source /etc/profile").
    login_commands: List[str] = field(default_factory=list)
    #: Read the login files before anything else runs. ``ssh host 'cmd'`` gets a
    #: shell that is neither login nor interactive, so none of /etc/profile,
    #: ~/.bash_profile or ~/.bashrc is read -- and those are exactly where a
    #: module system, a conda hook or a hand-installed program puts its PATH.
    #: Without this, a program that runs when you ssh in by hand is simply not
    #: found by the job, which is the single most common way a submission fails.
    load_profile: bool = True
    #: Off means the host is skipped by the monitor, submit wizard and the Host
    #: Monitor's live panel -- kept in the list rather than deleted, for a
    #: machine that is down for maintenance or a account you are between uses of.
    enabled: bool = True
    #: A local path that mirrors this host's filesystem (a Samba share, a
    #: mapped drive, an sshfs mount) -- if set, ``equal_path`` + a job's
    #: remote-relative path *is* the file, with nothing to download. Empty
    #: means there is no such mirror and results are fetched over the
    #: transport as before.
    equal_path: str = ""
    #: Arguments every submission to this host carries -- ``-W group_list=gr1``
    #: on a machine that bills by group, say. A preset's own come after.
    submit_options: str = ""
    #: Off keeps the Host Monitor from sampling load and memory here. A
    #: supercomputer's login node is shared by hundreds of people: its load is
    #: theirs, not a measure of anything this user submitted, and a probe
    #: every few seconds is exactly the traffic its admins ask people not to
    #: make. The card still shows the host's jobs.
    monitor_usage: bool = True
    #: Seconds between Host Monitor samples of this host; 0 follows the
    #: window's own setting.
    monitor_interval: int = 0
    #: Seconds between job status polls of this host; 0 follows the global
    #: interval. A slow queue on a busy login node can be asked less often
    #: than a workstation without slowing everything else down.
    poll_interval: int = 0
    server_url: str = ""
    server_id: str = ""
    server_key_path: str = ""
    server_ca_file: str = ""
    server_allow_lan_http: bool = False

    @property
    def is_local(self) -> bool:
        """True when the job runs on this machine, over no network at all.

        WSL counts: it is this machine's own kernel and disk, reached through a
        process rather than a socket. Everything that asks this question --
        whether a hostname is needed, whether there is a password to prompt for,
        whether a connection can fail -- wants the same answer for both.
        """
        return self.backend in (BACKEND_LOCAL, BACKEND_WSL)

    def environment_commands(self) -> List[str]:
        """The login files to read, then whatever the user added.

        Order matters and follows what a login shell does: the system file, then
        the per-user login file, then the interactive one. Each is guarded, so a
        host missing any of them is not an error, and ``|| true`` keeps a
        dotfile that exits non-zero from taking the job down with it.

        Nothing is emitted for a Windows host: its commands are PowerShell, and
        it is driven with -NoProfile deliberately.
        """
        if not self.load_profile or self.scheduler == SCHEDULER_WINDOWS:
            return list(self.login_commands or [])
        return list(PROFILE_COMMANDS) + list(self.login_commands or [])

    @property
    def is_job_server(self) -> bool:
        return self.backend == BACKEND_JOB_SERVER

    @property
    def usage_sampled(self) -> bool:
        """Whether the Host Monitor asks this host for its load.

        A Job Server answers from its own API, so the login-node concern
        behind ``monitor_usage`` does not apply; that flag is stored False
        for every Job Server host and is not consulted for one.
        """
        return True if self.is_job_server else bool(self.monitor_usage)

    @property
    def uses_remote_runner(self) -> bool:
        """A queue on the host only makes sense where there is not one already.

        Both no-queue schedulers qualify -- bash and Windows each have their
        own runner. A real cluster does not: it already has a scheduler, and a
        second one on the login node is what sysadmins object to.
        """
        return (
            not self.is_job_server
            and self.concurrency_mode == MODE_RUNNER
            and self.scheduler
            in (
                SCHEDULER_SHELL,
                SCHEDULER_WINDOWS,
            )
        )

    @property
    def target(self) -> str:
        if self.is_job_server:
            return self.server_url
        if self.backend == BACKEND_WSL:
            return f"WSL: {self.wsl_distro}" if self.wsl_distro else "WSL"
        if self.is_local:
            return "this machine"
        return f"{self.username}@{self.hostname}" if self.username else self.hostname

    def _mirror_root(self) -> str:
        """The local directory :attr:`equal_path` names.

        Kept as the user spelled it where that is already absolute. It is a
        local path but may use POSIX spelling while the plugin runs on Windows
        (for example ``/mnt/cluster``), and resolving that through ``abspath``
        would silently turn it into ``G:\\mnt\\cluster``. Only a relative root
        is resolved.
        """
        expanded_root = os.path.expanduser(self.equal_path)
        is_absolute = (
            os.path.isabs(expanded_root)
            or posixpath.isabs(expanded_root)
            or ntpath.isabs(expanded_root)
        )
        return expanded_root if is_absolute else os.path.abspath(expanded_root)

    def local_root(self) -> str:
        """The directory on *this* machine holding this host's jobs, or "".

        ``equal_path`` for a host reached over a network. For a host that *is*
        this machine it is the host's own ``remote_root``: a local backend's
        job directory is already a path here, so it needs no mirror configured
        to be one -- which is why the Hosts dialog does not offer the field for
        it, and why nothing used to treat a local host as owning its own files.

        WSL is deliberately excluded although it is ``is_local``: its remote
        root is a path inside the distribution's own filesystem, not one this
        side can open by that name.
        """
        if self.is_job_server:
            return ""
        if self.backend == BACKEND_LOCAL:
            root = os.path.expanduser(str(self.remote_root or ""))
            return os.path.abspath(root) if root else ""
        return self._mirror_root() if self.equal_path else ""

    def mirrored_path(self, relative_path: str) -> str:
        """The local path ``relative_path`` (posix-separated, under the job's
        remote directory) maps to under :attr:`equal_path`, or "" if this host
        has no mirror configured."""
        if not self.equal_path or not relative_path:
            return ""
        parts = [p for p in relative_path.replace("\\", "/").split("/") if p]
        mirror_root = self._mirror_root()
        return os.path.join(mirror_root, *parts) if parts else mirror_root

    def owns_local_path(self, path: str) -> bool:
        """True when ``path`` is inside the directory this host keeps jobs in.

        A file the user has just written into the share that *is* the cluster's
        filesystem is, as far as they are concerned, already on the cluster --
        so that is the host to offer them. The same is true, and more plainly
        so, of a file already inside a local host's own job root.
        """
        from .local_paths import is_within

        return is_within(path, self.local_root())

    def mirrored_job_dir(self, remote_dir: str) -> str:
        """The directory on this machine holding this job's files, or "".

        For a local host that is the job directory itself: it ran here, so its
        outputs are already on this disk under exactly that name. Without this
        a local job's own results were listed as "On Host (Not Downloaded)" and
        had to be copied to a second place before they could be opened -- and
        ``equal_path``, the way round it, is not offered for a local host
        precisely because its root is already local.
        """
        if not remote_dir:
            return ""
        if self.backend == BACKEND_LOCAL:
            return os.path.abspath(os.path.expanduser(str(remote_dir)))
        if not self.equal_path or not self.remote_root:
            return ""
        remote = str(remote_dir).replace("\\", "/").rstrip("/") or "/"
        root = str(self.remote_root).replace("\\", "/").rstrip("/") or "/"
        remote_norm = posixpath.normpath(remote)
        root_norm = posixpath.normpath(root)
        if remote_norm == root_norm:
            # The job runs in the root itself, which is the mirror root. Taken
            # from _mirror_root rather than through mirrored_path(""), which
            # answers "" for a path with no segments -- so this branch used to
            # compute an empty relative path and then throw the answer away.
            return self._mirror_root()
        if not remote_norm.startswith(root_norm.rstrip("/") + "/"):
            return ""
        return self.mirrored_path(remote_norm[len(root_norm.rstrip("/")) :].lstrip("/"))

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "HostProfile":
        host = _from_dict(cls, data)
        if "concurrency_mode" not in (data or {}):
            # Saved before the helper queue existed, so this host has been
            # chaining lanes all along. A new profile defaults to the runner,
            # but an upgrade must not quietly move someone's jobs onto a
            # different scheduler while they are not looking.
            host.concurrency_mode = MODE_LANES
        if "runner_detect" not in (data or {}):
            # Saved when 0 meant "ask the machine". Keep that host detecting
            # rather than silently handing its queue a budget of nothing.
            host.runner_detect = not (host.runner_cores or host.runner_memory_mb)
        if "load_profile" not in (data or {}):
            # An existing host has been running without the login files read,
            # and whatever it runs today works that way. Reading them now could
            # change which build of a program a running batch resolves to, so
            # the new behaviour is for new profiles only.
            host.load_profile = False
        return host


@dataclass
class SubmitPreset:
    """Reusable resource request + command template for one host."""

    id: str = field(default_factory=new_id)
    host_id: str = ""
    name: str = "default"
    queue: str = ""
    account: str = ""
    walltime: str = ""
    nodes: int = 1
    ntasks: int = 1
    cpus_per_task: int = 1
    memory: str = ""
    #: NVIDIA GPUs the job needs, by count. 0 asks for none, and nothing about
    #: such a job changes. Which GPUs is the scheduler's choice: SLURM's gres,
    #: PBS's ngpus, the helper queue and the Job Server each hand the job its
    #: devices through ``CUDA_VISIBLE_DEVICES``.
    gpus: int = 0
    modules: List[str] = field(default_factory=list)
    pre_commands: List[str] = field(default_factory=list)
    #: {input} / {stem} / {1} ... are substituted at submit time.
    command_template: str = "orca {input} > {stem}.out"
    fetch_globs: List[str] = field(
        default_factory=lambda: ["*.out", "*.log", "*.xyz", "*.hess", "*.fchk"]
    )
    auto_download: bool = True
    #: Open the downloaded results in MoleditPy. Chosen per job in the submit
    #: wizard, and off unless ticked there.
    open_result: bool = False
    extra_directives: List[str] = field(default_factory=list)
    #: Typed after the submit verb, before the script: ``qsub <this> run.sh``.
    #: For what a site wants on the command line rather than as a directive,
    #: and appended after the host's own :attr:`HostProfile.submit_options`.
    submit_options: str = ""
    priority: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SubmitPreset":
        return _from_dict(cls, data)


@dataclass
class Job:
    """One tracked calculation."""

    id: str = field(default_factory=new_id)
    name: str = ""
    host_id: str = ""
    host_name: str = ""
    scheduler: str = SCHEDULER_SLURM
    remote_dir: str = ""
    remote_job_id: str = ""
    state: str = STATE_NEW
    rc: Optional[int] = None
    submitted_at: float = 0.0
    started_at: float = 0.0
    updated_at: float = field(default_factory=time.time)
    finished_at: float = 0.0
    local_dir: str = ""
    input_files: List[str] = field(default_factory=list)
    #: The job runs in a directory the *user* prepared, rather than in one this
    #: plugin made for it. Everything the wrapper writes is then named per job
    #: (see :attr:`script_name`), because that directory is shared: it holds the
    #: user's own files, and very likely other jobs submitted into it as well.
    remote_dir_provided: bool = False
    #: A file already on the host, standing in for the uploaded input in
    #: ``{input}`` / ``{stem}``. Relative to :attr:`remote_dir`.
    remote_input: str = ""
    #: Wrapper script name; empty means the scheduler's shared default.
    script_name: str = ""
    #: Completion sentinel name; empty means :data:`SENTINEL_NAME`.
    sentinel_name: str = ""
    #: sha256 of each file as it was uploaded, by name: a result of the same
    #: name is the job's own only if it differs.
    input_digests: Dict[str, str] = field(default_factory=dict)
    fetch_globs: List[str] = field(default_factory=list)
    auto_download: bool = True
    downloaded: bool = False
    downloaded_files: List[str] = field(default_factory=list)
    #: ``[size, mtime in ns]`` of each downloaded file as it was written here,
    #: by :func:`result_files.local_key`. Results go beside the input, where a
    #: later run of the same file name replaces them.
    download_stamps: Dict[str, Any] = field(default_factory=dict)
    #: Fetch everything the job wrote, not just :attr:`fetch_globs`, when it
    #: downloads by itself. Chosen per job in the submit wizard.
    download_all: bool = False
    #: Relative to remote_dir; what "Log" reads and what the round trip opens.
    log_file: str = ""
    command: str = ""
    #: The SubmitPreset used, snapshotted so Resubmit can reproduce the job
    #: even after the named preset is edited or deleted.
    preset: Dict[str, Any] = field(default_factory=dict)
    #: Id of the job this one was chained behind, on the same host. Its
    #: wrapper waits for that job's process before running anything.
    after_job_id: str = ""
    #: Chain on the predecessor *ending* rather than on it succeeding.
    chain_any: bool = False
    #: Epoch second before which the job must not start. 0 means "now".
    start_after: float = 0.0
    #: Started ahead of the queue on a host with no scheduler: past the job
    #: limit, the core and memory budgets, and every job waiting before it.
    force_run: bool = False
    last_error: str = ""
    server_job_id: str = ""
    server_id: str = ""
    owner_user_id: str = ""
    execution_os: str = ""
    last_server_state: str = ""
    #: Jobs a Job Server will start before this one while it waits; -1 when
    #: unknown or not waiting.
    server_queue_ahead: int = -1
    #: Position by submission time in the saved job list; 0 before numbering.
    number: int = 0
    priority: int = 0
    #: Free text for whatever the submitter wants to keep with the job. A Job
    #: Server receives it too and shows it in its lists and shared queue.
    note: str = ""
    #: Every note the job has had, oldest first: ``{"at", "note", "by"}``.
    #: A note can be rewritten, and the reason a job was run is exactly the
    #: kind of thing that gets overwritten by the next thought.
    note_history: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def is_active(self) -> bool:
        return self.state in ACTIVE_STATES

    @property
    def is_terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    def elapsed(self, now: Optional[float] = None) -> float:
        """Wall-clock seconds the job has been *running* (since it actually started).

        If :attr:`started_at` is set, counts from ``started_at`` to
        ``finished_at`` (or ``now``). If ``started_at`` is not set but the job
        is running or finished, falls back to ``submitted_at``.
        """
        start = self.started_at
        if not start:
            if (
                self.finished_at
                or self.state in (STATE_RUNNING, STATE_COMPLETING, STATE_DOWNLOADING)
                or self.is_terminal
            ):
                start = self.submitted_at
            else:
                return 0.0
        if not start:
            return 0.0
        end = self.finished_at or (now if now is not None else time.time())
        return max(0.0, end - start)

    def waiting(self, now: Optional[float] = None) -> float:
        """Wall-clock seconds the job spent waiting in the queue before starting.

        While the job is pending/queued, counts from ``submitted_at`` to ``now``.
        Once the job starts running (or finishes), freezes at the queue duration.
        """
        if not self.submitted_at:
            return 0.0
        end = self.started_at or self.finished_at or (now if now is not None else time.time())
        return max(0.0, end - self.submitted_at)

    def touch(self, state: Optional[str] = None) -> None:
        if state is not None:
            self.state = state
            if state == STATE_RUNNING and not self.started_at:
                self.started_at = time.time()
            if state in TERMINAL_STATES and not self.finished_at:
                self.finished_at = time.time()
        self.updated_at = time.time()

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Job":
        return _from_dict(cls, data)


def assign_job_numbers(jobs: List[Job]) -> None:
    """Number a list chronologically in memory, without writing its file."""
    # A job still uploading has submitted_at 0: keyed on that alone it was
    # numbered 1, then renumbered last once the scheduler accepted it.
    for number, job in enumerate(
        sorted(jobs, key=lambda job: (job.submitted_at or job.updated_at, job.id)), start=1
    ):
        job.number = number


def hold_reasons(job: Job, jobs: Dict[str, Job]) -> List[str]:
    """Manual and dependency gates; releasing one never removes the other."""
    if not job.is_active:
        return []
    reasons = ["Manual"] if job.state == STATE_HELD else []
    predecessor = jobs.get(job.after_job_id)
    if predecessor is not None and not predecessor.is_terminal:
        reasons.append(f"After: {predecessor.name or predecessor.id}")
    return reasons
