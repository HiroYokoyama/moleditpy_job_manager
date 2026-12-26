"""A tiny job queue that lives on the remote machine.

``nohup`` is not a scheduler: on a host with no queue nothing decides what runs
when. Chained lanes (see ``store.chain_lane_tail``) fix that without leaving
anything on the host, but the order is fixed at submit time -- a job that
finishes early cannot let the next one start, and a cancelled job leaves a gap
in its chain.

This module is the other option: a small bash runner holding a priority queue (FIFO for equal priorities).
It exits the moment the queue empties, so nothing is left running on a shared
login node between batches.

Layout under ``<remote_root>/.moleditpy_runner/``::

    lock/       the single-instance lock (an atomic mkdir), holding pid
    queue/      job_0001_<id>.sh, job_0002_<id>.sh, ... ordered by priority, then number
    running/    the script while its job runs
    pids/       the wrapper pid for each running job
    done/       the script once the job has ended, kept
    status/     the exit code the runner observed, kept
    tmp/        scripts being uploaded, before they are moved into queue/
    sequence    the highest dispatch number ever issued here

**The queue is just numbered shell scripts.** Each one is self-contained -- it
cds into its job directory and runs the wrapper -- so the queue can be read,
reordered or emptied over plain ssh with ``ls`` and ``mv``, and a job that has
run is still exactly the script that ran it. Nothing needs this plugin to make
sense of it.

Five rules make it safe, and each exists because the obvious version is wrong:

**Scripts are uploaded to ``tmp/`` and moved into ``queue/``.** ``mv`` within
one filesystem is atomic, so the runner can never start a half-uploaded script
-- which uploading straight into ``queue/`` would allow.

**The number only ever climbs, and is claimed on the host.** It *is* the
dispatch order. Deriving it from the queue restarted the count as soon as a
user cleared ``done/`` -- which is their disk and their right -- and the next
job then sorted ahead of everything still waiting. The highest ever issued is
kept in ``sequence``, and the new number is one past that or the queue,
whichever is greater. Names are zero padded so a plain ``ls`` reads in order,
and the runner sorts numerically so passing 9999 does not invert it.

**Nothing that is a record is overwritten or deleted.** Entries move
``queue/`` -> ``running/`` -> ``done/`` and stay, and so does ``status/``. What
does go is a finished job's pid file, the lock, and -- in the wrapper, before
its trap is installed -- a stale ``.moleditpy_rc`` from an earlier run in the
same directory, so that a killed run cannot report the previous attempt's exit
code as its own. The runner script is named after the plugin version, so an
upgrade is a new file rather than a rewrite of the one a running runner is
reading by byte offset.

**A job is claimed by moving it out of ``queue/``.** Two runners racing for the
same entry cannot both win a ``mv``, so nothing is ever dispatched twice.

**The runner re-checks the queue after releasing its lock.** Otherwise a job
enqueued between "the queue is empty" and "the lock is gone" would sit there
with nobody left to run it: whoever enqueued it saw a live runner and so did
not start one. Having released the lock, the runner looks again and takes it
back if something arrived. This is the whole reason a runner that exits
immediately is safe -- without it, exiting on an empty queue silently drops
work.
"""

from __future__ import annotations

import re
import sys
from typing import List, Optional, Sequence

from .remote_paths import quote
from .models import MAX_PRIORITY, MIN_PRIORITY, validate_priority

#: Directory the runner keeps its state in, under the host's remote root.
RUNNER_DIRNAME = ".moleditpy_runner"
#: The unversioned name, kept for the test harnesses and for reading a runner
#: written by a version of this plugin that predates versioned names. What
#: the plugin writes and starts is :func:`runner_script_name`.
RUNNER_SCRIPT_NAME = "moleditpy_runner.sh"
#: Queue entries are bash scripts in this flavour.
ENTRY_SUFFIX = ".sh"
#: The runner's own log, for when a user asks why nothing started.
RUNNER_LOG_NAME = "runner.log"
#: Records which runner script the host already has, so a submission does not
#: upload an identical one every time. Holds the plugin's own version -- the
#: runner script is fixed for the life of a release, so the version is as
#: reliable an identifier as a content hash and, unlike one, is something a
#: user reading the directory over plain ssh can actually recognise.
VERSION_NAME = "runner.version"

#: Holds the slot count, re-read every pass so the limit can be changed
#: without restarting the runner.
SLOTS_NAME = "slots"
#: What "no limit" means to the helper, which needs a number. High enough never
#: to be the binding constraint, so the core budget is what actually schedules.
UNLIMITED_SLOTS = 9999
#: Holds the number of cores the runner may hand out. Written by the plugin;
#: defaults to the machine's own core count when absent.
CORES_NAME = "cores"
#: Header line by which a job asks for cores.
CORES_TAG = "# moleditpy-cores:"


def entry_cores(cores) -> int:
    """The core count written into a queue entry.

    0 is a request for none, and both helpers honour it; only a missing count
    means the old default of one core.
    """
    return 1 if cores is None else max(0, int(cores))


#: Holds the megabytes of memory the runner may hand out. Absent means the
#: machine's own total; 0 means do not schedule on memory at all.
MEMORY_NAME = "memory"
#: Header line by which a job asks for memory, always in megabytes.
MEMORY_TAG = "# moleditpy-memory:"

PRIORITY_TAG = "# moleditpy-priority:"
PRIORITY_DIR = "priorities"
FORCED_DIR = "forced"

#: Holds the number of NVIDIA GPUs the runner may hand out. Absent means count
#: them with ``nvidia-smi -L``; a host with no NVIDIA driver then has none.
GPUS_NAME = "gpus"
#: Header line by which a job asks for GPUs. Absent means none.
GPUS_TAG = "# moleditpy-gpus:"
#: ``<entry>`` holds the comma-separated device indices a running job was
#: given. The count alone would let two one-GPU jobs both land on GPU 0.
GPU_DIR = "gpu_devices"

#: How often the runner reaps finished jobs and dispatches waiting ones. Every
#: pass reads helper metadata; calculation outputs are read only on request.
RUNNER_POLL_SECONDS = 5

#: Sub-directories the runner needs.
SUBDIRS = (
    "held",
    "after_any",
    "queue",
    "running",
    "done",
    "pids",
    "tmp",
    "status",
    PRIORITY_DIR,
    FORCED_DIR,
    GPU_DIR,
)

#: Presence of this file stops the runner dispatching anything new. Running
#: jobs are left alone -- pausing a queue must never kill work in progress.
PAUSED_NAME = "paused"

#: Header lines a queued script may carry. They are comments, so the script
#: still runs by hand, and the runner reads them with one `sed`.
AFTER_TAG = "# moleditpy-after:"
REQUIRE_SUCCESS_TAG = "# moleditpy-require-success:"

#: Written into ``status/<entry>`` when a job can never run: its dependency
#: failed, or was never queued at all.
STATUS_BLOCKED = "blocked"

#: Width of the sequence number. Four digits so a plain ``ls`` reads in order;
#: the runner sorts numerically, so passing 9999 costs nothing but the tidiness
#: of the listing.
SEQUENCE_WIDTH = 4

#: The highest number ever issued on this host. The queue is the other source
#: -- a number in use is obviously taken -- but only this one survives a user
#: clearing ``done/``, and a sequence that restarts puts a new job *ahead* of
#: everything still waiting.
SEQUENCE_NAME = "sequence"

#: Both flavours' queue entries. The suffix says which shell runs it; the
#: number and the job id mean the same thing in each.
_ENTRY_RE = re.compile(r"^job_(\d+)_([A-Za-z0-9]+)\.(?:sh|ps1)$")


def flavour_for(host):
    """The runner implementation this host's shell can actually execute.

    Two modules, one set of names: the constants, the entry format and the
    listing parser are shared, so bash and PowerShell cannot drift apart on
    what a queue entry is called or what a header means.
    """
    from .models import SCHEDULER_WINDOWS

    if host.scheduler == SCHEDULER_WINDOWS:
        from . import remote_runner_ps

        return remote_runner_ps
    return sys.modules[__name__]


def slots_for(host) -> int:
    """How many jobs the helper on ``host`` may run at once.

    ``max_concurrent`` of 0 means "no limit" everywhere else in the plugin, and
    the helper needs a number. Passing 1 -- which is what ``or 1`` did -- turned
    the default host profile into a strictly serial queue: a user who had never
    set a limit got one job at a time, from a control that said *no limit*, with
    nothing on screen to explain it.

    With no job limit the core budget is the constraint instead, which is the
    whole point of runner mode: two jobs asking for four cores each run together
    on an eight-core machine, and a third waits for cores rather than for a
    slot it was never told about.
    """
    limit = max(0, int(host.max_concurrent or 0))
    return limit or UNLIMITED_SLOTS


def runner_dir(remote_root: str) -> str:
    """The runner's directory under a host's remote root."""
    root = (remote_root or "~/moleditpy_jobs").rstrip("/")
    return f"{root}/{RUNNER_DIRNAME}"


def entry_name(sequence: int, job_id: str, suffix: str = ".sh") -> str:
    """``job_0007_a1b2c3d4.sh`` -- sortable, and unique per job."""
    return f"job_{int(sequence):0{SEQUENCE_WIDTH}d}_{job_id}{suffix}"


class UnsafeEntry(ValueError):
    """A queue entry name that is not one this plugin ever wrote.

    An entry reaches a remote shell inside ``mv "queue/$entry"``, and it is
    read back from ``jobs.pmejbs`` -- a file that can come from a colleague, a
    backup or an email, so every field in it is untrusted the moment the user
    opens one. The queue-based schedulers quote the id for exactly this reason;
    the helper queue cannot, because the entry is half of a path built inside
    the command, so it refuses anything that is not the shape
    :func:`entry_name` writes.
    """


def require_entry(entry: str) -> str:
    """``entry`` if it is a name this plugin could have written; else raise."""
    name = str(entry or "").strip()
    if not _ENTRY_RE.match(name):
        raise UnsafeEntry(f"Not a queue entry this plugin wrote: {entry!r}")
    return name


def parse_entry(name: str) -> tuple:
    """``(sequence, job_id)`` for a queue entry, or ``(0, "")`` if unreadable."""
    match = _ENTRY_RE.match((name or "").strip())
    if not match:
        return (0, "")
    return (int(match.group(1)), match.group(2))


def next_sequence(existing: Sequence[str]) -> int:
    """One past the highest number already used, across every directory.

    Counted over queue, running *and* done: reusing the number of a finished
    job would put a new job ahead of everything waiting, since the number is
    the dispatch order.

    The plugin does not use this -- it claims a number from the host, which is
    the only way to keep counting across a cleared ``done/``. It is kept for
    reading a queue, and for the harnesses that build one.
    """
    highest = 0
    for name in existing or ():
        highest = max(highest, parse_entry(name)[0])
    return highest + 1


#: Prefix that starts a background process as the leader of its own process
#: group, where the host has ``setsid``. Expands to nothing where it has not
#: (macOS), which :func:`kill_job_command` allows for.
#:
#: A shell with no job control -- every ``bash -c`` this plugin runs, and the
#: runner -- puts what it backgrounds in *its own* process group. Every job the
#: runner started then shared one group with the runner, and with MoleditPy
#: itself on a local host, so killing "the job's" group took down the runner,
#: every other running job, and on a local host the application.
SETSID_PREFIX = "$(command -v setsid 2>/dev/null)"

#: This machine's name, as the lock records it. A home directory shared over
#: NFS by several login nodes has one queue and several process tables.
HOST_NAME_SH = "$(hostname 2>/dev/null || uname -n 2>/dev/null)"
#: Minutes a lock with no pid yet is taken to be a helper still starting.
LOCK_START_GRACE_MINUTES = 1
#: Minutes without a heartbeat after which a lock taken on another machine,
#: whose pid cannot be checked from here, is taken to be dead.
LOCK_HEARTBEAT_MINUTES = 10


def kill_job_command(pid: str) -> str:
    """Kill one job's process tree, and nothing else.

    ``pid`` is a shell word -- a quoted literal or ``"$p"``. The group is only
    killed when the job leads it (started through :data:`SETSID_PREFIX`); a
    job started by an older version shares its group with others, so only it
    and its direct children are signalled.
    """
    return (
        f"g=$(ps -o pgid= -p {pid} 2>/dev/null | tr -d ' '); "
        f'if [ -n "$g" ] && [ "$g" = {pid} ]; then kill -- -"$g" 2>/dev/null || kill {pid}; '
        f"else pkill -TERM -P {pid} 2>/dev/null; kill {pid}; fi"
    )


def build_job_script(
    job_dir: str,
    script_name: str,
    log_name: str,
    entry: str,
    directory: str,
    job_name: str = "",
    after_job_id: str = "",
    require_success: bool = True,
    cores: int = 1,
    memory_mb: int = 0,
    priority: int = 0,
    gpus: int = 0,
) -> str:
    """The small script the queue holds for one job.

    Self-contained on purpose: the runner does not interpret the body, it just
    runs it, so there is no format to get wrong and nothing for a job name to
    escape from. What the runner *does* read is the comment header -- how many
    cores the job wants, and what it has to wait for -- which keeps the script
    runnable by hand.

    The exit code is written to ``status/<entry>`` because the runner has no
    other way to know it: the wrapper's own sentinel lives in the job
    directory, which the runner does not read.
    """
    lines = ["#!/bin/bash"]
    lines.append(f"{PRIORITY_TAG} {validate_priority(priority)}")
    if job_name:
        lines.append("# MoleditPy job: " + " ".join(str(job_name).splitlines()))
    lines.append(f"{CORES_TAG} {entry_cores(cores)}")
    # Only when there is one: a job with no memory request waits for no memory,
    # which is what a blank field in the wizard has always meant.
    if int(memory_mb or 0) > 0:
        lines.append(f"{MEMORY_TAG} {int(memory_mb)}")
    if int(gpus or 0) > 0:
        lines.append(f"{GPUS_TAG} {int(gpus)}")
    if after_job_id:
        if not str(after_job_id).isalnum() or not str(after_job_id).isascii():
            raise ValueError("Invalid predecessor job identifier")
        lines.append(f"{AFTER_TAG} {after_job_id}")
        lines.append(f"{REQUIRE_SUCCESS_TAG} {1 if require_success else 0}")
    status_path = f"{directory.rstrip('/')}/status/{entry}"
    lines += [
        f"cd {quote(job_dir)} || exit 1",
        f"bash {quote(script_name)} > {quote(log_name)} 2>&1",
        "__moleditpy_rc=$?",
        f'echo "$__moleditpy_rc" > {quote(status_path)}',
        "exit $__moleditpy_rc",
        "",
    ]
    return "\n".join(lines)


#: nvidia-smi, or WSL's copy, which a non-login shell does not have on PATH.
NVIDIA_SMI_SH = '"$(command -v nvidia-smi 2>/dev/null || echo /usr/lib/wsl/lib/nvidia-smi)"'

#: The GPU half of the helper, one function per line so :func:`force_command`
#: can carry it too. Variables are prefixed: the runner's own ``want`` and
#: ``total`` are live around the call. ``pick_gpus <want> <total> <forced>``
#: prints the device list, lowest free first, or fails when too few are free;
#: a forced job shares the lowest busy ones instead of starting short.
GPU_FUNCTIONS_SH = (
    "\n".join(
        (
            "total_gpus() { _g=$(cat GPUS_NAME 2>/dev/null); "
            "if [ -z \"$_g\" ]; then _g=$(NVIDIA_SMI -L 2>/dev/null | grep -c '^GPU '); fi; "
            'case "$_g" in \'\'|*[!0-9]*) echo 0 ;; *) echo "$_g" ;; esac; }',
            "job_gpus() { _g=$(awk '/^GPUS_TAG /{print $3; exit}' \"$1\" 2>/dev/null); "
            'case "$_g" in \'\'|*[!0-9]*) echo 0 ;; *) echo "$_g" ;; esac; }',
            'pick_gpus() { _taken=" $(for _e in $(ls -1 running 2>/dev/null); do '
            "cat \"GPU_DIR/$_e\" 2>/dev/null; echo; done | tr ',\\n' '  ') \"; "
            '_free=; _busy=; _n=0; _i=0; while [ "$_i" -lt "$2" ]; do '
            'case "$_taken" in *" $_i "*) _busy="$_busy $_i" ;; '
            '*) _free="$_free $_i"; _n=$((_n+1)) ;; esac; _i=$((_i+1)); done; '
            '[ "$_n" -ge "$1" ] || [ "$3" = 1 ] || return 1; '
            "echo $_free $_busy | tr ' ' '\\n' | head -n \"$1\" | paste -sd, -; }",
        )
    )
    .replace("GPUS_NAME", GPUS_NAME)
    .replace("GPUS_TAG", GPUS_TAG)
    .replace("GPU_DIR", GPU_DIR)
    .replace("NVIDIA_SMI", NVIDIA_SMI_SH)
)


def build_runner_script(directory: str, poll_seconds: int = RUNNER_POLL_SECONDS) -> str:
    """The runner itself, with its own directory baked in.

    ``$0`` is not used to find that directory: the script is started under
    nohup from a shell whose working directory is not guaranteed, and the same
    assumption in the job wrappers made a real queue write its sentinel into a
    spool directory that had already been deleted.
    """
    quoted = quote(directory)
    # Fractional allowed: production passes 5, and the tests that drive a real
    # runner would otherwise pay a whole second per dispatch.
    poll = max(0.1, float(poll_seconds))
    return f"""#!/bin/bash
# MoleditPy remote job runner. Runs the scripts in queue/ in name order, at
# most `slots` at a time, and exits as soon as there is nothing left to run.
cd {quoted} || exit 1
SETSID={SETSID_PREFIX}
HOST={HOST_NAME_SH}

# A glob, not `ls | wc | tr`: three processes per call, several calls a pass,
# and a fork costs tens of milliseconds under Git Bash. An empty directory
# leaves the pattern unexpanded, which names nothing.
count() {{ set -- "$1"/*; if [ -e "$1" ] || [ -L "$1" ]; then echo $#; else echo 0; fi; }}

positive() {{ case "$1" in ''|*[!0-9]*|0) echo "$2" ;; *) echo "$1" ;; esac; }}

slots() {{
  # Re-read every pass, so the limits can be changed without a restart.
  positive "$(cat {SLOTS_NAME} 2>/dev/null)" 1
}}

total_cores() {{
  c=$(cat {CORES_NAME} 2>/dev/null)
  if [ -z "$c" ]; then
    # Physical cores, not hardware threads: `nproc` counts the latter, and a
    # budget of twelve on a six-core machine lets two six-core jobs thrash.
    {CORE_COUNT_SH}
  fi
  positive "$c" 1
}}

total_memory() {{
  m=$(cat {MEMORY_NAME} 2>/dev/null)
  if [ -z "$m" ]; then
    # Nothing found means memory is not scheduled on at all, which is safer
    # than inventing a budget and stalling the queue on it.
    {MEMORY_TOTAL_SH}
  fi
  case "$m" in ''|*[!0-9]*) echo 0 ;; *) echo "$m" ;; esac
}}

{GPU_FUNCTIONS_SH}

# One sed that stops at the first match; the braces and ;}} keep BSD sed happy.
header() {{ sed -n "/^$2/{{s|^$2 *||p;q;}}" "$1" 2>/dev/null; }}

job_priority() {{
  entry=${{1##*/}}
  if [ -f "{PRIORITY_DIR}/$entry" ]; then
    IFS= read -r value < "{PRIORITY_DIR}/$entry" || :
  else
    value=$(awk '/^# moleditpy-priority: / {{print $3; exit}}' "$1" 2>/dev/null)
  fi
  sign=1; magnitude=$value
  case "$value" in -*) sign=-1; magnitude=${{value#-}} ;; esac
  case "$magnitude" in ''|*[!0-9]*) magnitude=0 ;; esac
  if [ "${{#magnitude}}" -gt 4 ]; then magnitude=0; fi
  value=$((sign * 10#$magnitude))
  [ "$value" -ge {MIN_PRIORITY} ] && [ "$value" -le {MAX_PRIORITY} ] || value=0
  printf '%s\\n' "$value"
}}

queue_order() {{
  for path in queue/job_*; do
    [ -f "$path" ] || continue
    name=${{path##*/}}
    sequence=${{name#job_}}; sequence=${{sequence%%_*}}
    printf '%s %s %s\\n' "$(job_priority "$path")" "$sequence" "$name"
  done | sort -k1,1nr -k2,2n -k3,3 | awk '{{print $3}}'
}}

# 0 is a request for no cores at all; only a missing or garbled count is one.
job_cores() {{
  c=$(header "$1" '{CORES_TAG}')
  case "$c" in ''|*[!0-9]*) echo 1 ;; *) echo $((10#$c)) ;; esac
}}

# 0 when the job asked for none, which is what a blank Memory field means.
job_memory() {{
  m=$(header "$1" '{MEMORY_TAG}')
  case "$m" in ''|*[!0-9]*) echo 0 ;; *) echo "$m" ;; esac
}}

used_cores() {{
  total=0
  for e in $(ls -1 running 2>/dev/null); do
    total=$((total + $(job_cores "running/$e")))
  done
  echo "$total"
}}

used_memory() {{
  total=0
  for e in $(ls -1 running 2>/dev/null); do
    total=$((total + $(job_memory "running/$e")))
  done
  echo "$total"
}}

# Where a job id currently is, as "<dir> <entry>". Nothing printed if the job
# was never queued here at all.
# A glob, not ls | grep | head: that was three processes per directory, and
# under Git Bash each one costs tens of milliseconds on every dispatch pass.
find_entry() {{
  for d in held queue running done; do
    for e in "$d"/job_*_"$1".sh; do
      if [ -e "$e" ]; then echo "$d ${{e#*/}}"; return 0; fi
    done
  done
  return 1
}}

block() {{ mv "queue/$1" "done/$1" 2>/dev/null && echo {STATUS_BLOCKED} > "status/$1"; }}

reap() {{
  for entry in $(ls -1 running 2>/dev/null); do
    # Over once it has written its exit code, whether or not its process is
    # gone: a finished job is an orphan, and stays a zombie that `kill -0`
    # still finds until init reaps it -- a second or two per job holding its
    # slot, and for ever in a container whose init never reaps.
    if [ ! -e "status/$entry" ]; then
      pid=$(cat "pids/$entry" 2>/dev/null)
      if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
        continue
      fi
      # A forced start holds the entry with its own shell's pid, swaps the
      # job's in and exits. Between the read and the check above, that left a
      # dead pid for a job just starting: moved to done/ before bash had
      # opened its script, it never ran. A changed pid waits for the next pass.
      [ "$(cat "pids/$entry" 2>/dev/null)" = "$pid" ] || continue
    fi
    # An empty pid file means the job could not be started at all; either way
    # it is over, and leaving it in running/ would hold its cores for ever.
    mv "running/$entry" "done/$entry" 2>/dev/null
    rm -f "pids/$entry" "{GPU_DIR}/$entry"
  done
}}

# True when everything $1 waits for has happened. A job whose dependency can
# never be satisfied is moved aside rather than left in the queue: it would
# otherwise keep this runner alive for ever, and a runner that exits when the
# queue empties must have no way to be stuck with an immortal queue.
ready() {{
  after=$(header "queue/$1" '{AFTER_TAG}')
  [ -z "$after" ] && return 0
  loc=$(find_entry "$after") || {{ block "$1"; return 1; }}
  set -- "$1" $loc
  [ "$2" = "done" ] || return 1
  [ -f "after_any/$1" ] && return 0
  need=$(header "queue/$1" '{REQUIRE_SUCCESS_TAG}')
  [ "$need" = "1" ] || return 0
  rc=$(cat "status/$3" 2>/dev/null)
  if [ "$rc" = "0" ]; then return 0; fi
  block "$1"
  return 1
}}

start_entry() {{
  entry=$1
  # Claiming a job *is* moving it: two runners cannot both win this mv, so
  # no job is ever dispatched twice.
  mv "queue/$entry" "running/$entry" 2>/dev/null || return
  # Recorded before the start, so the next pick in this pass sees them taken.
  if [ -n "$2" ]; then mkdir -p {GPU_DIR}; echo "$2" > "{GPU_DIR}/$entry"; fi
  # The job script redirects its own output, so the wrapper's streams go
  # nowhere. The braces matter: `A && nohup B & echo $!` backgrounds the
  # whole list, and the subshell then holds this runner's stdout open until
  # the job ends -- which would stall the queue behind it.
  # Its own process group, so cancelling it cannot reach this runner or the
  # jobs beside it.
  # Only for a job that asked: an empty CUDA_VISIBLE_DEVICES hides every GPU,
  # and a job that reserved none has always seen whatever the machine has.
  ( if [ -n "$2" ]; then export CUDA_VISIBLE_DEVICES="$2"; fi
    {{ $SETSID nohup bash "running/$entry" > /dev/null 2>&1 < /dev/null & }} && echo $! ) \\
    > "tmp/$entry.pid" 2>/dev/null
  # Written then moved, as the exit code is: `>` empties pids/ before the
  # pid is in it, and a cancel reading it then found nothing to kill and
  # reported success.
  mv -f "tmp/$entry.pid" "pids/$entry" 2>/dev/null
}}

dispatch_forced() {{
  for marker in {FORCED_DIR}/job_*; do
    [ -f "$marker" ] || continue
    entry=${{marker##*/}}
    if [ -f "queue/$entry" ]; then
      ready "$entry" || continue
      devs=
      wantgpu=$(job_gpus "queue/$entry")
      if [ "$wantgpu" -gt 0 ]; then
        gpucap=$(total_gpus)
        [ "$wantgpu" -gt "$gpucap" ] && wantgpu=$gpucap
        [ "$wantgpu" -gt 0 ] && devs=$(pick_gpus "$wantgpu" "$gpucap" 1)
      fi
      start_entry "$entry" "$devs"
    elif [ -f "tmp/$entry" ] || [ -f "held/$entry" ]; then
      continue
    fi
    rm -f "$marker"
  done
}}

dispatch() {{
  dispatch_forced
  # Pausing stops new work only. Killing what is already running would make
  # "pause" mean "throw away the last six hours".
  [ -f {PAUSED_NAME} ] && return 0
  # The machine's size is read only once a job could start. With no limits
  # file it is detected -- a dozen processes, lscpu and /proc pipelines --
  # and most passes start nothing: the queue is empty or every slot is busy.
  [ "$(count running)" -lt "$(slots)" ] || return 0
  cap=
  gpucap=
  # Sorted on the number itself, not as text: past 9999 the padding runs out
  # and `sort` puts job_10000 before job_9999, which is the dispatch order
  # inverted at exactly the point a queue has been busy for a long time.
  for entry in $(queue_order); do
    [ "$(count running)" -lt "$(slots)" ] || break
    ready "$entry" || continue
    if [ -z "$cap" ]; then
      cap=$(total_cores)
      memcap=$(total_memory)
    fi
    want=$(job_cores "queue/$entry")
    wantmem=$(job_memory "queue/$entry")
    # A job asking for more than the machine has would otherwise wait for ever;
    # give it everything instead, which means it runs on its own.
    [ "$want" -gt "$cap" ] && want=$cap
    if [ "$memcap" -gt 0 ] && [ "$wantmem" -gt "$memcap" ]; then wantmem=$memcap; fi
    if [ $(($(used_cores) + want)) -gt "$cap" ]; then
      # Reserve room for the next priority-ordered job instead of letting small jobs jump the
      # queue, which would starve anything asking for most of the machine.
      break
    fi
    # Memory is a second budget, checked the same way and for the same reason:
    # two jobs of 90G on a 120G machine must not both start because the cores
    # happened to be free. Overcommitting memory does not merely slow a machine
    # down, it gets a calculation killed hours in.
    if [ "$memcap" -gt 0 ] && [ $(($(used_memory) + wantmem)) -gt "$memcap" ]; then
      break
    fi
    # GPUs are the third budget, held by device rather than by sum: the job
    # waits until enough are free, then is told which through
    # CUDA_VISIBLE_DEVICES. nvidia-smi is asked only once a job wants one.
    devs=
    wantgpu=$(job_gpus "queue/$entry")
    if [ "$wantgpu" -gt 0 ]; then
      [ -n "$gpucap" ] || gpucap=$(total_gpus)
      [ "$wantgpu" -gt "$gpucap" ] && wantgpu=$gpucap
      if [ "$wantgpu" -gt 0 ]; then
        devs=$(pick_gpus "$wantgpu" "$gpucap" 0) || break
      fi
    fi
    start_entry "$entry" "$devs"
  done
}}

while :; do
  # The heartbeat another login node judges this lock by; see
  # ensure_runner_command.
  {{ echo $$ > lock/beat; }} 2>/dev/null
  reap
  dispatch
  if [ "$(count running)" -eq 0 ] && [ "$(count queue)" -eq 0 ]; then
    rm -rf lock
    # Look again now the lock is gone. A job enqueued between the test above
    # and the release would otherwise sit in the queue for ever: whoever put
    # it there saw a live runner, and so did not start one.
    if [ "$(count queue)" -eq 0 ]; then
      exit 0
    fi
    # Something arrived. Take the lock back -- unless a new runner beat us to
    # it, in which case that one will dispatch the job and this one is done.
    mkdir lock 2>/dev/null || exit 0
    echo "$HOST" > lock/host
    echo $$ > lock/pid
    echo holds1 > lock/features
    continue
  fi
  sleep {poll:g}
done
"""


def prepare_command(directory: str) -> str:
    """Create the runner's directories. Safe to repeat."""
    subdirs = " ".join(f'"{name}"' for name in SUBDIRS)
    return f"mkdir -p {quote(directory)} && cd {quote(directory)} && mkdir -p {subdirs}"


def claim_sequence_command(directory: str) -> str:
    """Take the next dispatch number, and print it. Never goes backwards.

    The number *is* the dispatch order, so it must only ever climb. Deriving it
    from the queue alone did not: clearing ``done/`` -- which a user is entitled
    to do, it is their disk -- restarted the count, and the next job then sorted
    ahead of everything still waiting and jumped the queue.

    So the highest number ever issued is kept on the host as well, and the new
    number is one past whichever is greater. Two clients racing here can come
    away with the same number; that is a tie in the ordering, broken by the job
    id in the name, and not a job running out of turn.
    """
    quoted = quote(directory)
    return (
        "cd " + quoted + " 2>/dev/null || exit 1; "
        "n=$(cat " + SEQUENCE_NAME + " 2>/dev/null); "
        "case \"$n\" in ''|*[!0-9]*) n=0 ;; esac; "
        "for d in held queue running done; do "
        'for e in $(ls -1 "$d" 2>/dev/null); do '
        # ${e#job_} then %%_* leaves just the number, with no call to sed.
        "m=${e#job_}; m=${m%%_*}; "
        "case \"$m\" in ''|*[!0-9]*) continue ;; esac; "
        # 10# or a zero-padded number is read as octal, and 0008 is an error.
        'm=$((10#$m)); if [ "$m" -gt "$n" ]; then n=$m; fi; '
        "done; done; "
        "n=$((n+1)); "
        "echo $n > "
        + SEQUENCE_NAME
        + ".tmp && mv -f "
        + SEQUENCE_NAME
        + ".tmp "
        + SEQUENCE_NAME
        + "; echo $n"
    )


def parse_sequence(stdout: str) -> int:
    """The number :func:`claim_sequence_command` printed, or 0 if it said none."""
    for line in reversed((stdout or "").splitlines()):
        token = line.strip()
        if token.isdigit():
            return int(token)
    return 0


def runner_script_name(version: str) -> str:
    """The runner script's file name for one version of the plugin.

    Named after the version, so a new one is a *new file* and the old one
    stays where it is until :func:`cleanup_stale_command` removes it. Two
    reasons the file must never be overwritten in place, and the second is
    not optional:

    A runner already up is executing that file, and **bash reads a script as it
    goes** -- it seeks by byte offset rather than loading the whole thing. Write
    different contents over a script bash is part way through and it resumes at
    an offset into text that has moved, running whatever fragment now lives
    there. Nothing warns; the queue simply misbehaves.

    And a script that ran a job is worth keeping, at least until the next
    submission: the queue is readable over plain ssh precisely so that a user
    can see what ran.
    """
    return f"moleditpy_runner_v{version}.sh"


def setup_command(
    directory: str, slots: int, cores: int, memory_mb: int = 0, gpus: Optional[int] = None
) -> str:
    """Everything a submission has to settle before queueing, in one call.

    Four round trips became one. Each of them was a separate ``ssh`` process,
    and the OpenSSH backend cannot multiplex on Windows -- so on that platform
    they were four full handshakes on the way to every single submission.

    Prints the version of the runner script already on the host, or nothing:
    that is what lets the caller skip re-uploading a script the host already
    has, which is the last of the fixed costs and the only one that is an scp.
    """
    # Built before the f-string, not inside it: nesting the same quote inside
    # an f-string expression is Python 3.12 syntax, and this package supports
    # 3.9. The same shape has already shipped a module that would not import.
    version_path = quote(f"{directory.rstrip('/')}/{VERSION_NAME}")
    # Printed only when the script that version names is really still there:
    # reporting a version whose file has been deleted would have the caller
    # skip the upload and then start a runner that does not exist.
    # Absolute, not relying on the cd that prepare_command left behind.
    prefix = quote(f"{directory.rstrip('/')}/moleditpy_runner_v")
    report = (
        f"v=$(cat {version_path} 2>/dev/null); "
        f'if [ -n "$v" ] && [ -f {prefix}"$v".sh ]; then echo "$v"; fi'
    )
    parts = [
        prepare_command(directory),
        set_slots_command(directory, slots),
        set_cores_command(directory, cores),
        set_memory_command(directory, memory_mb),
        set_gpus_command(directory, gpus),
        report,
    ]
    return "; ".join(parts)


def store_version_command(directory: str, version: str) -> str:
    """Record which runner script is on the host, after uploading it."""
    return f"cd {quote(directory)} && echo {quote(version)} > {VERSION_NAME}"


def list_command(directory: str) -> str:
    """Every entry the runner knows about, as ``<state> <entry>`` lines.

    One command covers every job on the host -- the same contract the
    queue-based schedulers meet with a single ``squeue``.
    """
    return (
        f"cd {quote(directory)} 2>/dev/null || exit 0; "
        "for d in held queue running done; do "
        'for e in $(ls -1 "$d" 2>/dev/null); do echo "$d $e"; done; '
        "done"
    )


def parse_listing(stdout: str) -> dict:
    """``{job_id: "queue"|"running"|"done"}`` from :func:`list_command`."""
    states = {}
    for line in (stdout or "").splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        where, entry = parts
        job_id = parse_entry(entry)[1]
        if job_id and where in ("held", "queue", "running", "done"):
            states[job_id] = where
    return states


def enqueue_command(directory: str, entry: str, *, force: bool = False) -> str:
    """Move an uploaded script from ``tmp/`` into ``queue/``."""
    entry = require_entry(entry)
    marker = f'touch "{FORCED_DIR}/{entry}" && ' if force else ""
    return f'cd {quote(directory)} && {marker}mv "tmp/{entry}" "queue/{entry}"'


def ensure_runner_command(directory: str, script_name: str) -> str:
    """One command that guarantees a runner is up, and is safe to repeat.

    Run *after* the job is in the queue, never before: a runner started first
    can empty the queue and exit before the job arrives, whereas one started
    afterwards always sees it.

    A lock whose pid is dead is reclaimed -- a runner killed with SIGKILL, or a
    rebooted machine, would otherwise lock the host out of its own queue for
    ever. Two cases cannot be judged by the pid, and are judged by age instead.
    Between ``mkdir lock`` and the pid being written a helper is still being
    started, and a second ensure that took the empty lock for a dead one
    started a second helper, each spending the whole core and memory budget.
    And a lock taken on another login node sharing this directory names a pid
    in that node's process table: it is reclaimed only once the helper's
    heartbeat has stopped, rather than at once by every other node -- whose
    second helper then also retired the first one's running jobs as ended.
    """
    grace = LOCK_START_GRACE_MINUTES
    beat = LOCK_HEARTBEAT_MINUTES
    return (
        f"cd {quote(directory)} 2>/dev/null || exit 1; "
        # The script has to be there. nohup reports success for a file that
        # does not exist -- bash fails a moment later, in the background, into
        # the runner log -- so "started" would be a lie and the queue would
        # simply never move.
        f'if [ ! -f "{script_name}" ]; then echo missing; exit 1; fi; '
        f"h={HOST_NAME_SH}; "
        # Reclaim a lock left behind by a runner that is no longer alive.
        "if [ -d lock ]; then p=$(cat lock/pid 2>/dev/null); o=$(cat lock/host 2>/dev/null); "
        'if [ -n "$o" ] && [ "$o" != "$h" ]; then '
        f'[ -n "$(find lock -mmin -{beat} 2>/dev/null | head -n 1)" ] || rm -rf lock; '
        'elif [ -n "$p" ]; then kill -0 "$p" 2>/dev/null || rm -rf lock; '
        f'elif [ -z "$(find lock -mmin -{grace} 2>/dev/null | head -n 1)" ]; then rm -rf lock; fi; fi; '
        # mkdir is the lock: atomic, and unlike flock it behaves on NFS, which
        # is where a cluster's home directory usually lives.
        'if mkdir lock 2>/dev/null; then echo "$h" > lock/host; '
        f'{{ {SETSID_PREFIX} nohup bash "{script_name}" '
        f'> "{RUNNER_LOG_NAME}" 2>&1 < /dev/null & }} '
        "&& echo $! > lock/pid && echo holds1 > lock/features && echo started; "
        "else echo running; fi"
    )


def cancel_command(directory: str, entry: str) -> str:
    """Cancel whether the job is waiting or already running.

    A waiting job is cancelled by taking it out of the queue, which frees its
    slot at once -- the thing chained lanes cannot do.
    """
    entry = require_entry(entry)
    return (
        f"cd {quote(directory)} 2>/dev/null || exit 0; "
        f'for d in held queue; do if mv "$d/{entry}" "done/{entry}" 2>/dev/null; then echo dequeued; exit 0; fi; done; '
        f'p=$(cat "pids/{entry}" 2>/dev/null); '
        '[ -n "$p" ] || exit 0; ' + kill_job_command('"$p"')
        # The process group, so the payload dies with its wrapper.
    )


def release_command(directory: str, entry: str) -> str:
    """Let a still-queued job start even though what it waits for did not succeed.

    Cancelling one job in a chain must not throw away the jobs behind it. The
    runner blocks a dependent whose predecessor did not exit 0, and a cancelled
    predecessor leaves no exit code at all -- so without this, cancelling the
    middle job of a chain quietly killed the rest of it.

    The release is an ``after_any/`` marker beside the entry, never a rewrite
    of it: rewriting a queued script raced the runner's claim, and a claim
    landing between the read and the write left the job both running and
    back in ``queue/``, to be run a second time. Only a live helper older
    than the marker still gets its header rewritten, since it reads nothing
    else; ``sed -i`` is avoided there because it needs an argument on BSD and
    macOS and none on GNU.
    """
    entry = require_entry(entry)
    return (
        f"cd {quote(directory)} 2>/dev/null || exit 0; "
        f'{{ [ -f "held/{entry}" ] || [ -f "queue/{entry}" ]; }} || exit 0; '
        f'mkdir -p after_any && touch "after_any/{entry}" || exit 1; '
        f'p=$(cat lock/pid 2>/dev/null); f="queue/{entry}"; '
        'if [ -f "$f" ] && [ -n "$p" ] && kill -0 "$p" 2>/dev/null && '
        '[ "$(cat lock/features 2>/dev/null)" != holds1 ]; then '
        f'sed \'s|^{REQUIRE_SUCCESS_TAG} .*|{REQUIRE_SUCCESS_TAG} 0|\' "$f" > "tmp/{entry}" '
        f'&& mv "tmp/{entry}" "$f"; fi; echo released'
    )


#: What :func:`force_command` prints when it started the job, and when the job
#: was no longer waiting in the queue to be started. Shared by both flavours.
FORCED = "forced"
NOT_QUEUED = "notqueued"


def force_command(directory: str, entry: str) -> str:
    """Start one waiting job now, past the job limit, the budgets and the order.

    For a small check that should not wait behind hours of work. The helper is
    not asked to do it -- a helper already up may be one an older version of
    the plugin started, which knows nothing of forcing -- so this does what its
    dispatch does, from outside: claim the entry by moving it, start it in its
    own process group, record the pid. The helper then counts it as running,
    holds later jobs back for its cores, and reaps it like any other.

    The pid file is created *before* the claim, holding this shell's own pid.
    The helper's reaper moves a running entry with no live pid to ``done/``,
    and it runs concurrently with this command: claiming first left a moment
    in which the job was in ``running/`` with no pid at all, and a reap landing
    there would retire a job that was about to start -- reported LOST once it
    finished. ``set -C`` makes the placeholder an exclusive create, so it can
    never overwrite the pid of a job the helper itself has just started. If
    the helper claims the entry first, its own ``mv -f`` replaces the
    placeholder before it reaps anything, since it does both in one thread.
    """
    entry = require_entry(entry)
    return (
        f"cd {quote(directory)} 2>/dev/null || exit 1; "
        f'[ -f "queue/{entry}" ] || {{ echo {NOT_QUEUED}; exit 0; }}; '
        f'( set -C; echo $$ > "pids/{entry}" ) 2>/dev/null || {{ echo {NOT_QUEUED}; exit 0; }}; '
        f'if ! mv "queue/{entry}" "running/{entry}" 2>/dev/null; then '
        # Cancelled in between: nothing will ever reap this pid file.
        f'[ -e "done/{entry}" ] && rm -f "pids/{entry}"; echo {NOT_QUEUED}; exit 0; fi; '
        f"SETSID={SETSID_PREFIX}; " + GPU_FUNCTIONS_SH.replace("\n", "; ") + "; "
        # A forced job takes free GPUs first and shares busy ones past that,
        # as the helper's own forced dispatch does.
        f'_w=$(job_gpus "running/{entry}"); _d=; '
        'if [ "$_w" -gt 0 ]; then _t=$(total_gpus); [ "$_w" -gt "$_t" ] && _w=$_t; '
        '[ "$_w" -gt 0 ] && _d=$(pick_gpus "$_w" "$_t" 1); fi; '
        f'if [ -n "$_d" ]; then mkdir -p {GPU_DIR}; echo "$_d" > "{GPU_DIR}/{entry}"; '
        "export CUDA_VISIBLE_DEVICES=$_d; fi; "
        f'( {{ $SETSID nohup bash "running/{entry}" > /dev/null 2>&1 < /dev/null & }} && echo $! ) '
        f'> "tmp/{entry}.pid" 2>/dev/null; '
        f'mv -f "tmp/{entry}.pid" "pids/{entry}" 2>/dev/null; echo {FORCED}'
    )


def queue_detail_command(directory: str) -> str:
    """The queue as the helper sees it: what runs, what waits, and its limits.

    Lines of ``paused 1``, ``limit <name> <value>`` and
    ``entry <running|queue> <entry> <cores> <memory_mb> <priority> <gpus> [<devices>]``,
    the devices only for a running job that was given some. Read on request
    only -- one ``awk`` per entry is nothing for a person asking, and too much
    for every poll.
    """
    limits = " ".join((SLOTS_NAME, CORES_NAME, MEMORY_NAME, GPUS_NAME))
    awk = (
        f"awk '/^{CORES_TAG}/{{c=$3}} /^{MEMORY_TAG}/{{m=$3}} /^{PRIORITY_TAG}/{{p=$3}} "
        f'/^{GPUS_TAG}/{{g=$3}} END{{print (c==""?1:c+0), m+0, p+0, g+0}}\''
    )
    return (
        f"cd {quote(directory)} 2>/dev/null || exit 0; "
        f"if [ -f {PAUSED_NAME} ]; then echo paused 1; fi; "
        f'for n in {limits}; do v=$(cat "$n" 2>/dev/null); '
        'if [ -n "$v" ]; then echo "limit $n $v"; fi; done; '
        "for d in running held queue; do "
        'for e in $(ls -1 "$d" 2>/dev/null); do '
        f'v=$({awk} "$d/$e" 2>/dev/null); '
        f'if [ -f "{PRIORITY_DIR}/$e" ]; then '
        f'p=$(cat "{PRIORITY_DIR}/$e"); '
        'v="$(echo "$v" | cut -d\' \' -f1-2) $p $(echo "$v" | cut -d\' \' -f4)"; fi; '
        f'x=$(cat "{GPU_DIR}/$e" 2>/dev/null); '
        'echo "entry $d $e $v $x"; '
        "done; done"
    )


def parse_queue_detail(stdout: str) -> dict:
    """What :func:`queue_detail_command` printed, in dispatch order.

    Shared by both flavours. Waiting entries use priority then numeric sequence,
    matching dispatch. Older reports without a priority imply zero.
    """
    detail: dict = {"paused": False, "limits": {}, "running": [], "waiting": []}
    for line in (stdout or "").splitlines():
        parts = line.split()
        if not parts:
            continue
        if parts[0] == "paused":
            detail["paused"] = True
        elif parts[0] == "limit" and len(parts) == 3 and parts[2].isdigit():
            detail["limits"][parts[1]] = int(parts[2])
        elif parts[0] == "entry" and len(parts) >= 3:
            sequence, job_id = parse_entry(parts[2])
            if not job_id:
                continue
            numbers = [int(p) if p.isdigit() else 0 for p in parts[3:5]] + [0, 0]
            item = {
                "entry": parts[2],
                "sequence": sequence,
                "job_id": job_id,
                # 0 is a job that asked for no cores; a report without the
                # field at all is the old default of one.
                "cores": numbers[0] if len(parts) > 3 and parts[3].isdigit() else 1,
                "memory_mb": numbers[1],
                "priority": (
                    int(parts[5])
                    if len(parts) > 5
                    and re.fullmatch(r"-?[0-9]{1,4}", parts[5])
                    and MIN_PRIORITY <= int(parts[5]) <= MAX_PRIORITY
                    else 0
                ),
                # Absent from a report by a helper from before GPUs: none.
                "gpus": int(parts[6]) if len(parts) > 6 and parts[6].isdigit() else 0,
                "gpu_devices": (
                    [int(d) for d in parts[7].split(",") if d.isdigit()] if len(parts) > 7 else []
                ),
            }
            item["held"] = parts[1] == "held"
            detail["running" if parts[1] == "running" else "waiting"].append(item)
    detail["running"].sort(key=lambda item: (item["sequence"], item["entry"]))
    detail["waiting"].sort(key=lambda item: (-item["priority"], item["sequence"], item["entry"]))
    return detail


def set_hold_command(directory: str, entry: str, held: bool) -> str:
    """Move the entry atomically: a successful hold wins against dispatch."""
    entry = require_entry(entry)
    source, target = ("queue", "held") if held else ("held", "queue")
    compatible = (
        (
            "p=$(cat lock/pid 2>/dev/null); "
            'if [ -n "$p" ] && kill -0 "$p" 2>/dev/null && '
            '[ "$(cat lock/features 2>/dev/null)" != holds1 ]; then '
            'echo "An older helper is running; let its queue finish before holding jobs." >&2; exit 1; fi; '
        )
        if held
        else ""
    )
    return (
        f"cd {quote(directory)} || exit 1; " + compatible + f"mkdir -p held || exit 1; "
        f'if mv "{source}/{entry}" "{target}/{entry}" 2>/dev/null; then echo updated; '
        f'elif [ -f "{target}/{entry}" ]; then echo updated; else echo {NOT_QUEUED}; fi'
    )


def set_priority_command(directory: str, entry: str, priority: int) -> str:
    """Atomically override the priority of an entry that is still waiting."""
    entry = require_entry(entry)
    priority = validate_priority(priority)
    return (
        f"cd {quote(directory)} || exit 1; "
        f'{{ [ -f "queue/{entry}" ] || [ -f "held/{entry}" ]; }} || {{ echo {NOT_QUEUED}; exit 0; }}; '
        f"mkdir -p {PRIORITY_DIR} || exit 1; "
        "priority_temp=$(mktemp tmp/priority.XXXXXX) || exit 1; "
        f'printf "%s\\n" {priority} > "$priority_temp" && '
        f'mv -f "$priority_temp" "{PRIORITY_DIR}/{entry}" || exit 1; '
        f'if {{ [ -f "queue/{entry}" ] || [ -f "held/{entry}" ]; }}; then echo updated; else echo {NOT_QUEUED}; fi'
    )


def set_slots_command(directory: str, slots: int) -> str:
    """Change the job limit under a running runner; it re-reads it each pass."""
    return f"cd {quote(directory)} 2>/dev/null && echo {max(1, int(slots))} > {SLOTS_NAME}"


#: Counts *physical* cores, not hardware threads.
#:
#: ``nproc`` reports logical processors, so hyperthreading doubles it: on a
#: six-core machine it says twelve, and a budget of twelve lets two jobs that
#: each asked for six run on six real cores. Quantum chemistry does not gain
#: from that -- it thrashes. lscpu first (Linux), then sysctl (macOS), then
#: /proc/cpuinfo counted as socket+core pairs so a two-socket machine is not
#: counted as one; ``nproc`` only if none of them answered, since a slightly
#: generous budget beats refusing to schedule at all.
CORE_COUNT_SH = (
    "c=$(lscpu -p=core,socket 2>/dev/null | grep -v '^#' | sort -u | wc -l | tr -d ' '); "
    'if [ -z "$c" ] || [ "$c" = "0" ]; then c=$(sysctl -n hw.physicalcpu 2>/dev/null); fi; '
    'if [ -z "$c" ] || [ "$c" = "0" ]; then '
    "c=$(awk -F: '/^physical id/ {p=$2} /^core id/ {print p\"-\"$2}' /proc/cpuinfo 2>/dev/null "
    "| sort -u | wc -l | tr -d ' '); fi; "
    'if [ -z "$c" ] || [ "$c" = "0" ]; then '
    "c=$(nproc 2>/dev/null || getconf _NPROCESSORS_ONLN 2>/dev/null); fi"
)

#: Total memory in MB. /proc/meminfo is kB and is on every Linux; sysctl covers
#: macOS. Nothing found leaves it 0, which means "do not schedule on memory".
MEMORY_TOTAL_SH = (
    "m=$(awk '/^MemTotal:/ {print int($2/1024)}' /proc/meminfo 2>/dev/null); "
    'if [ -z "$m" ]; then '
    "m=$(sysctl -n hw.memsize 2>/dev/null | awk '{print int($1/1048576)}'); fi"
)

#: Asks the machine what it has, with the runner's own fallbacks, so the number
#: offered in the dialog is the one the queue would have detected for itself.
#: Threads are reported alongside so the dialog can say which is which.
PROBE_RESOURCES = (
    f"{CORE_COUNT_SH}; {MEMORY_TOTAL_SH}; "
    "t=$(nproc 2>/dev/null || getconf _NPROCESSORS_ONLN 2>/dev/null); "
    f"g=$({NVIDIA_SMI_SH} -L 2>/dev/null | grep -c '^GPU '); "
    'echo "cores=${c:-0} threads=${t:-0} memory=${m:-0} gpus=${g:-0}"'
)


def probe_command() -> str:
    """One command reporting the host's core count and total memory."""
    return PROBE_RESOURCES


def parse_probe(stdout: str) -> tuple:
    """``(cores, memory_mb, threads)`` from :func:`probe_command`; 0 if unread.

    Shared by both flavours, so bash and PowerShell cannot disagree about how
    the answer is spelled.
    """
    found = {"cores": 0, "threads": 0, "memory": 0}
    for line in (stdout or "").splitlines():
        for token in line.split():
            key, _, value = token.partition("=")
            if key in found and value.isdigit():
                found[key] = int(value)
    return found["cores"], found["memory"], found["threads"]


def parse_probe_gpus(stdout: str) -> int:
    """The NVIDIA GPU count :func:`probe_command` reported; 0 if none or unread."""
    for line in (stdout or "").splitlines():
        for token in line.split():
            key, _, value = token.partition("=")
            if key == "gpus" and value.isdigit():
                return int(value)
    return 0


def set_memory_command(directory: str, memory_mb: int) -> str:
    """Change the memory budget, in MB. 0 restores the machine's own total."""
    value = max(0, int(memory_mb or 0))
    path = quote(f"{directory.rstrip('/')}/{MEMORY_NAME}")
    if not value:
        return f"rm -f {path}"
    return f"cd {quote(directory)} 2>/dev/null && echo {value} > {MEMORY_NAME}"


def gpus_for(host) -> Optional[int]:
    """The GPU budget to hand the helper: None lets it count them itself.

    A detecting host counts them unless a number was set for it anyway, as
    with its cores. Otherwise 0 is a budget of none, not "ask the machine":
    a profile that says no GPUs must not start using them behind the user.
    """
    gpus = max(0, int(getattr(host, "runner_gpus", 0) or 0))
    if getattr(host, "runner_detect", False) and not gpus:
        return None
    return gpus


def set_gpus_command(directory: str, gpus: Optional[int]) -> str:
    """Change how many GPUs the runner may hand out; None counts them.

    Unlike cores, 0 is a budget and is written: a host whose profile says it
    has no GPUs must not start counting them behind the user's back.
    """
    path = quote(f"{directory.rstrip('/')}/{GPUS_NAME}")
    if gpus is None:
        return f"rm -f {path}"
    return f"cd {quote(directory)} 2>/dev/null && echo {max(0, int(gpus))} > {GPUS_NAME}"


def set_cores_command(directory: str, cores: int) -> str:
    """Change how many cores the runner may hand out. 0 restores ``nproc``."""
    value = max(0, int(cores))
    path = quote(f"{directory.rstrip('/')}/{CORES_NAME}")
    if not value:
        return f"rm -f {path}"
    return f"cd {quote(directory)} 2>/dev/null && echo {value} > {CORES_NAME}"


def pause_command(directory: str, paused: bool) -> str:
    """Hold the queue, or let it move again.

    Only new dispatches are held: a pause that killed running jobs would mean
    "throw away the last six hours", which is not what anyone means by it.
    """
    path = quote(f"{directory.rstrip('/')}/{PAUSED_NAME}")
    return f"touch {path}" if paused else f"rm -f {path}"


def is_paused_command(directory: str) -> str:
    """Prints ``paused`` or ``running``."""
    path = quote(f"{directory.rstrip('/')}/{PAUSED_NAME}")
    return f"if [ -f {path} ]; then echo paused; else echo running; fi"


__all__: List[str] = [
    "AFTER_TAG",
    "PRIORITY_TAG",
    "PRIORITY_DIR",
    "set_priority_command",
    "set_hold_command",
    "CORES_NAME",
    "CORES_TAG",
    "FORCED",
    "FORCED_DIR",
    "NOT_QUEUED",
    "force_command",
    "parse_queue_detail",
    "queue_detail_command",
    "VERSION_NAME",
    "MEMORY_NAME",
    "MEMORY_TAG",
    "GPUS_NAME",
    "GPUS_TAG",
    "GPU_DIR",
    "GPU_FUNCTIONS_SH",
    "gpus_for",
    "set_gpus_command",
    "PAUSED_NAME",
    "UNLIMITED_SLOTS",
    "slots_for",
    "setup_command",
    "store_version_command",
    "REQUIRE_SUCCESS_TAG",
    "STATUS_BLOCKED",
    "release_command",
    "is_paused_command",
    "pause_command",
    "prepare_command",
    "set_cores_command",
    "set_memory_command",
    "RUNNER_DIRNAME",
    "RUNNER_LOG_NAME",
    "RUNNER_POLL_SECONDS",
    "RUNNER_SCRIPT_NAME",
    "SEQUENCE_WIDTH",
    "SLOTS_NAME",
    "SUBDIRS",
    "build_job_script",
    "build_runner_script",
    "cancel_command",
    "enqueue_command",
    "ensure_runner_command",
    "entry_name",
    "list_command",
    "next_sequence",
    "parse_entry",
    "parse_listing",
    "prepare_command",
    "runner_dir",
    "set_slots_command",
]
