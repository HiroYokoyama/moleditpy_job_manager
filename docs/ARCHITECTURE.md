# Architecture

Job Manager sits between the input generators and the result analyzers: it
uploads an input over SSH, submits it to a queue, watches the queue on a slow
timer, fetches the outputs when the job ends, and hands the result to whichever
plugin already claims that file type.

## Layers

```
                 ┌─────────────────────────────────────────────┐
   Qt dialogs    │ jobs_dialog   submit_dialog   hosts_dialog   │  GUI thread only
                 └───────────────────────┬─────────────────────┘
                                         │ signals
                 ┌───────────────────────▼─────────────────────┐
   coordination  │ JobService  ── owns ──▶ JobPoller (QTimer)   │  GUI thread,
                 │      │                        │              │  dispatches workers
                 └──────┼────────────────────────┼──────────────┘
                        │ worker threads         │ worker threads
                 ┌──────▼────────────────────────▼──────────────┐
   blocking      │ runner: submit / poll / fetch / cancel / tail │  no Qt, no network
   operations    │ schedulers: slurm·pbs·sge·shell·windows       │  knowledge here
                 └───────────────────────┬──────────────────────┘
                                         │
                 ┌───────────────────────▼──────────────────────┐
   transport     │ Transport ABC → OpenSSHTransport | Paramiko   │  the only code
                 └──────────────────────────────────────────────┘
                                         │
                 ┌───────────────────────▼──────────────────────┐
   persistence   │ JobStore → ~/.moleditpy/job_manager/*.json    │
                 └──────────────────────────────────────────────┘
```

### Why these seams

**`runner` and `schedulers` contain no Qt and no transport detail.** They take a
`Transport` and run synchronously, which is what lets the whole workflow be
tested against a fake transport with no event loop and no network.

**`Transport` is two methods and a file copy** (`run`, `upload`, `download`).
Everything above it — schedulers, poller, UI — talks only to that interface, so
a new backend is one file.

**The store is the single writer of job state, on the GUI thread.** Workers
return plain data through signals; nothing touches a widget off-thread.

**The service is not owned by any window.** It is created either by opening a
window or, at plugin load, by `_resume_tracking()` finding active jobs left
over from a previous session — because tracking that stops when MoleditPy is
restarted is not tracking. It then outlives every window: closing the monitor
must not stop polling. The status-bar counter is the only thing that says so
while no window is open, and it is installed alongside the service, once.

Cost when there is nothing to do: `_resume_tracking()` reads the job list — a
file the plugin would read anyway — and stops there if no job is active. No
service, no timer, no connection.

## Threading

| Runs on | What |
|---|---|
| GUI thread | every dialog, `JobService`, `JobPoller`, all store writes |
| `QThreadPool` (3) | submit, download, cancel, tail, test-connection |
| `QThreadPool` (2) | polling, at most one in flight per host |

Blocking calls (`Transport.run`, `upload`, `download`) must only ever be called
from a worker. Anything that needs to *ask* the user something — a password, a
confirmation — has to happen on the GUI thread **before** the worker is
dispatched, because a worker cannot open a dialog. That is why
`credentials.ensure_password()` is called from the dialogs and never from the
poller.

## Polling

* **One status call per host per cycle**, never one per job: a user with 40
  queued jobs still costs the login node a single `squeue`.
* **Slow by default** — 120 s, floor 5 s, and anything under 30 s shows a
  warning in the toolbar. A shared login node is not a status API.
* **The timer stops** when nothing is active and restarts on the next submit.
* **Errors back off** exponentially to 15 minutes, per host; a Job Server to 2 minutes.
* **One poll in flight per host**, so a slow poll cannot stack up behind itself.
* Each poll opens a transport and **closes it in a `finally`** — without that,
  every cycle leaked a ControlMaster socket directory and a persistent `ssh`
  process for the life of the session.

## How a job's completion is detected

The generated run script writes the payload's exit code to `.moleditpy_rc`, at
an absolute path baked into a variable rather than the bare name:

```bash
__moleditpy_sentinel=/path/to/job/dir/.moleditpy_rc
trap '__moleditpy_rc=$?; echo "$__moleditpy_rc" > "$__moleditpy_sentinel.tmp" && mv -f "$__moleditpy_sentinel.tmp" "$__moleditpy_sentinel"' EXIT
trap 'exit 143' TERM
trap 'exit 130' INT
trap 'exit 129' HUP
```

Absolute, and via a variable rather than repeating the quoted path: a command
template that `cd`s elsewhere without returning changes the directory the trap
runs in too, and a relative sentinel path would follow it there instead of
landing where the poller looks -- reporting a real failure as LOST. A literal
absolute path repeated inside the trap's own single-quoted body has the same
problem one level down: a local Windows root has both backslashes and a colon,
which forces `shlex.quote` to wrap it in single quotes that close the trap's
quoting early. The variable is quoted once, outside the trap, and referenced
by name inside it.

A job that has disappeared from the queue is then resolved by reading that one
file, which avoids depending on `sacct` (frequently disabled) or on parsing
site-specific `qstat -f` output.

* **File present with 0** → `DONE`.
* **File present, non-zero** → `FAILED`, with the code shown in the table.
* **File absent** → `LOST`: the job left the queue without the wrapper
  finishing.

Written beside itself and renamed, in both languages, because the reading side
cannot tell an empty file from a missing one. `>` and `Set-Content` both
truncate before they write, and a poll landing in that window would read
nothing and report a finished job as `LOST`. A rename is one step.

The name is fixed only because the directory usually is the plugin's own, with
one job in it. A job running where the *user* prepared its files
(`Job.remote_dir_provided`) writes `.moleditpy_rc_<job id>` instead, along with
`moleditpy_<id>.sh` and `moleditpy_<id>.log` — `runner.name_job_files` decides,
`runner.sentinel_for` reads it back, and a job stored before any of this existed
falls back to the shared name. Without that, two jobs submitted into one
prepared directory would share a sentinel, and whichever finished first would
decide what both were reported to have done.

Both traps matter. The `EXIT` trap alone is not enough for a payload that calls
`exit` itself — it would never reach a trailing `echo`. The signal traps are
what stop a job the scheduler *kills* (walltime, preemption, `scancel`, node
drain) from reaching the `EXIT` trap with `$?` still 0 and being recorded as a
clean success.

The Windows scheduler writes the same file from the same three states, in
PowerShell:

```powershell
try   { <payload>; $__moleditpy_rc = $LASTEXITCODE; $__moleditpy_done = $true }
catch { $__moleditpy_rc = 1 }
finally {
    if (-not $__moleditpy_done -and $null -ne $LASTEXITCODE) { $__moleditpy_rc = $LASTEXITCODE }
    Set-Content -Path .moleditpy_rc.tmp -Value $__moleditpy_rc -Encoding ascii
    Move-Item -LiteralPath .moleditpy_rc.tmp -Destination .moleditpy_rc -Force
}
```

`try/finally` is what `trap ... EXIT` is for, and the completion flag is what
`exit` inside the payload would otherwise defeat — without it the sentinel kept
its placeholder and a job that exited 0 was recorded as `FAILED`.

There is **no Windows equivalent of the signal traps**. `TerminateProcess`
stops the process dead and no `finally` runs, so a killed job writes nothing
and is classified `LOST` rather than `FAILED (rc=143)`. `-Encoding ascii` is
not incidental either: `Set-Content` writes a BOM with most encodings on
Windows PowerShell 5.1, and a BOM in front of the exit code makes it
unparseable.

## The helper queue on the host

A host with no scheduler has nothing deciding what runs when. Chained lanes
(`store.chain_lane_tail`) answer that without leaving anything behind, but the
order is fixed at submit time and they know nothing about cores or memory. The
helper is the other answer: a small script on the host holding a priority
queue, in bash (`remote_runner.py`) or PowerShell (`remote_runner_ps.py`),
dispatching on physical cores and memory and exiting the moment its queue is
empty.

It is a subsystem in its own right — a live process on someone else's machine,
with a concurrency design that has to be right — so it has its own document:
**[RUNNER.md](RUNNER.md)**, covering the on-disk layout, the five rules that
make it safe, resource scheduling, dependencies, and the two flavours.

What matters at this level:

* **A job's directory is its state.** `held/`, `queue/`, `running/`, `done/` — nothing
  is tracked separately, which is what lets the whole queue be read over plain
  `ssh` with `ls`.
* **The wrapper is the same one every other backend runs**, so completion is
  detected identically: the sentinel above, not the runner's opinion.
* **Polling costs one command per host per cycle**, the same contract `squeue`
  meets.
* **Nothing that is a record is overwritten or deleted** — a running runner is
  reading its own script by byte offset, and a job's outputs are a record. The
  exceptions are deliberate and small: a finished job's pid file, the lock, and
  a stale sentinel cleared before a wrapper runs.

## State machine

```
NEW → UPLOADING → SUBMITTED → PENDING → RUNNING → COMPLETING ─┬→ DONE
                                                              ├→ FAILED
        (cancel) ─────────────────────────────────────────────┼→ CANCELLED
        (vanished, no sentinel) ──────────────────────────────┴→ LOST
                                          DONE/FAILED → DOWNLOADING → back
```

`ACTIVE_STATES` (`SUBMITTED`, `PENDING`, `RUNNING`, `COMPLETING`) are the ones
the poller still contacts the host for. `TERMINAL_STATES` never change again on
their own.

`QUEUED` and `BLOCKED` are **display states**: they are never stored and never
returned by a scheduler. Both describe a job the queue calls PENDING, and they
are derived on the way to the screen because the distinction is the user's, not
the queue's — waiting its turn, or waiting for something that already failed.
`store.chain_blocker()` decides, and it answers None for schedulers whose
dependency releases on the predecessor ending (`chain_releases_on_failure`) and
for jobs submitted with `chain_any`.

It walks the **whole chain**, not just the job in front. In A(failed) ← B ← C,
C is as dead as B: B never starts, so it never ends, so nothing behind it is
ever released. Only B used to count as blocked — which cost more than a wrong
label, since C then counted as a live lane and held one of the host's slots for
the rest of the session. `chain_any` is read at the link that meets the
failure rather than on the job being asked about, because a loose dependency
releases on a predecessor that *ended* badly and not on one that never ran.

## Persistence

Both files live in `~/.moleditpy/job_manager/`, **outside** the plugin folder:
the Plugin Installer replaces the whole package directory on update and carries
over only a file literally named `settings.json`, so anything kept beside the
code would be silently destroyed.

| File | Holds |
|---|---|
| `settings.json` | host profiles, submit presets, preferences, user command templates |
| `jobs.pmejdb` | tracked jobs — global on purpose, since HPC jobs outlive both the open project and the session |
| `archived/jobs_<date>.pmejdb` | lists written out by **Clear List**, never deleted automatically |
| `downloads/` | fetched results, one directory per job |

`.pmejdb` is a SQLite database containing `metadata` and `jobs` tables. Each job
row stores its complete JSON record and an internal revision; nested preset data
and commands remain text. `application_id` identifies the format and `user_version`
tracks DB schema independently of the job-record version. Foreign or newer schemas
and unexpected SQL objects are refused before writing.

Connections are short-lived and never shared between threads. Writers acquire a
`BEGIN IMMEDIATE` transaction before reading rows and commit only local changes.
A per-window baseline preserves other windows' additions, deletions and edits;
disjoint fields merge. Concurrent state observations use `updated_at` as a group,
so exit codes are not mixed with another observation's state. Conflicting edits
to the same ordinary field keep the committed value and log a warning.
Chronological numbering is recalculated inside the transaction. New files are
published only after a complete transaction, without overwriting a competing creator.
Rollback journaling leaves a completed portable export in one file.

`settings.json` and legacy `.pmejbs`/`jobs.json` lists retain atomic JSON writes.
Existing legacy lists remain active in place: load/reload never converts or saves.
The explicit Convert action verifies a new DB, preserves the original bytes in
`archived/`, then removes the legacy source and switches tracking. It refuses an
existing destination and in-progress transfers; other windows must close the
legacy list first. A stale window cannot recreate a source moved by conversion.
Save As offers both SQLite and legacy JSON without converting the current list.

Clear List archives carry a flag inside the file and stay read-only when moved.
Unmodified legacy originals archived by Convert are read-only while in this
store's archive folder. Unarchived lists opened elsewhere replace the active list
for this session; they are not merged into the default list. Settings, credentials
and result file contents are not embedded in portable job files.

Downloads are staged: each file arrives as `<name>.moleditpy-part` and is
renamed once the transfer completes. Results land in the directory the user is
working in, so a transfer cut off half way would otherwise leave a truncated
`.out` there under its real name, on top of the previous good copy.

## Module map

| Module | Responsibility |
|---|---|
| `__init__.py` | plugin entry point, menu actions, the public `submit_file()` and `submit_job()` handoffs |
| `models.py` | `HostProfile`, `SubmitPreset`, `Job`, canonical states. Pure stdlib |
| `store.py` | Settings, job-list routing/conversion, archives, preferences, pruning |
| `job_database.py` | SQLite transactions, portable snapshots and concurrent delta writes |
| `service.py` | session-scoped coordinator; owns the store, poller and passwords |
| `poller.py` | the timer, per-host backoff and the in-flight guard |
| `runner.py` | submit / poll / fetch / cancel / tail, blocking |
| `schedulers/` | per-queue directives, submit verb, status parsing |
| `transport/` | `Transport` ABC; the OpenSSH, paramiko, local and WSL backends |
| `credentials.py` | the password prompt, GUI thread only |
| `command_templates.py` | built-in command lines per program |
| `remote_paths.py` | POSIX path building and shell quoting |
| `dialect.py` | the non-job commands (mkdir, sentinel read, list, tail), per shell |
| `remote_runner.py` | the queue on the host: layout, generated script, commands |
| `remote_runner_ps.py` | the same queue, for a host with no POSIX shell |
| `tasks.py` | `BackgroundTask` / `run_async` on the shared pool |
| `status_widget.py` | the job counter in the host's status bar |
| `taskbar.py` | the same count on the application icon (Dock / task bar / launcher) |
| `notify.py` | the desktop notification raised when a job ends, and the one tray icon |
| `presence.py` | what the tray, the task bar and the monitor's title show; the counting is plain functions |
| `tray.py` | the tray icon's menu, status dot and tooltip, and what happens when MoleditPy closes |
| `handoff.py` | handing the jobs to a tray process of their own: launch and relaunch commands. Pure stdlib |
| `settings_dialog.py` | every standing preference, in one window |
| `ui_actions.py` | shared Qt actions for menu entries, shortcuts and monitor toolbar buttons |
| `instances.py` | which Job Managers are running, and asking one to show itself. Pure stdlib |
| `beacon.py` | one-time process registration, an in-memory loopback liveness responder, and answers to requests |
| `standalone.py` | the Job Manager without MoleditPy: a monitor opened by hand, and the tray process |
| `win_taskbar.py` | `ITaskbarList3` through ctypes: progress and thumbnail buttons on a Windows task bar button |
| `webhook.py` | the same line posted to a chat room (Slack, Discord, generic JSON) |
| `host_sampler.py` | load and memory per host, sampled while the Host Monitor or the web page is looking; one per service |
| `web_monitor.py` | the read-only page's loopback server, token and HTML. No Qt |
| `web_service.py` | when the page is served, what it is handed, and starting the sampler for a request |
| `api_core.py` | what an API request *means*: routing, validation, serialisation. Pure stdlib |
| `api_server.py` | the loopback HTTP server, the token, and the hop onto the GUI thread |
| `api_client.py` | the client another program uses, and its command line. Pure stdlib |
| `input_scan.py` | the memory and core request stated in an input file |
| `*_dialog.py` | the windows |

## Component boundaries in 2.5.2

The plugin entry point owns the session service. A window is a view of that
session; closing the monitor does not stop tracking jobs. The store remains the
single writer of settings and job records on the GUI thread.

### Submission and execution

`JobService` remains the public QObject facade. `SubmissionWorkflow` owns job
creation, chaining waits, submission completion and failure handling. Transports,
signals, the thread pool and poller belong to the service, rather than being
duplicated in the workflow. A predecessor wait resolves before acquiring the
transport, and the service hook remains late-bound.

`runner` coordinates blocking host operations. `input_names` owns shell filename
validation and upload collision detection. Single-job submissions from the UI,
API and direct runner calls refuse colliding upload names before remote writes.
The Windows scheduler checks names without case distinctions. Independent batch
jobs can still use the same filename.

`result_files` owns discovery, fetch patterns, destination containment and atomic
downloads. It preserves the private staging directory and link containment
checks. Scheduler modules, transports, and the Bash/PowerShell helper protocols
remain separate components with their existing execution tests.

### Persistence and API

`JobStore` owns persistence, mutations and dependency-cache invalidation.
`store_io` owns atomic JSON writes and safe CSV cells. `DependencyGraph` computes
lanes, predecessors and blockers from the current jobs mapping; store calls
create a fresh view so replacing a loaded job list cannot retain stale jobs.

The API has three supporting modules: `api_types` for its shared schema, errors
and deferred responses; `api_security` for token and endpoint files; and
`api_inputs` for resolving and validating request fields. `api_core` coordinates
routes and serializes responses. These modules import without Qt. `api_server`
still binds loopback, defaults to disabled, and queues handlers onto the GUI
thread. Existing imports from `api_core`, `runner` and `store` are retained.

### Views and callback ownership

| Component | Responsibility |
|---|---|
| `file_table` | Ordered file paths, selection, move and remove operations |
| `input_files_panel` | Picker request, atomic paste validation and path controls |
| `submission_resources` | Resource, download and queue widgets with explicit callbacks |
| `submission_templates` | Template selection and user preferences using explicit controls |
| `host_profile_form` | Connection/resource fields and profile collection |
| `job_table` | Table model, filters, state colors and display formatting |
| `job_actions` | Monitor action definitions and shortcuts with explicit callbacks |
| `host_widgets` | Host cards, meters and history graphs |
| `result_view` | Bounded text viewing and routing results through host file openers |

Dialogs coordinate these components with the session service. Public dialog
entry points and existing form attributes remain available. Components take the
controls or callbacks they need, rather than relying on dialog mixins or a
general-purpose attribute proxy.

Window-owned background operations connect to QObject receivers parented to the
window. Qt delivers their slots on the owner's thread and disconnects pending
answers when it is destroyed. Receivers delete themselves after completion;
callbacks may safely destroy their own owner. Operations without a window owner
retain their existing callback behavior.

Service shutdown stops both polling and host sampling, including an open monitor's
sampler. It clears pending operations before queuing transport cleanup, then waits
for the worker pool; clearing afterward would discard queued connection cleanup.

### Validation

Run `python -m pytest tests/ -q -n auto`, `ruff format job_manager tests`, and
`ruff check job_manager tests`. CI covers the three headless Python versions,
real Qt, Windows execution/native taskbar behavior, and the main application's
PluginContext integration. Boundary regressions cover optional Qt imports,
legacy shared-type identity, replaced job lists, upload collisions before
remote writes, standalone widgets and queued callback destruction.

## The `submit_file()` handoff

Other plugins hand a freshly written input straight to the wizard:

```python
job_manager.submit_file(paths, name="")   # → True if the wizard opened
```

They find this plugin through the host's plugin list rather than importing it
(plugins are not importable by name from each other) and identify it by this
attribute, so a plugin that merely shares the name but predates the API is
correctly treated as absent. ORCA and Gaussian Input Generator Pro use it for
their **Submit to Cluster...** buttons; see `cluster_link.py` in either repo for
the ~40-line pattern. The name and signature are a contract and will not change
without a major version.

## The local API

Off unless the `api_enabled` preference is set, in which case `_resume_api()`
starts it at load, the same way `_resume_tracking()` starts polling.

```
   another program ──HTTP──▶ api_server (socket thread)
                                  │ queued signal, blocking
                                  ▼
                             api_core.JobApi ─────▶ JobService.submit(...)
                              (GUI thread)
```

Two constraints shape it, and neither is about HTTP:

**The store has one writer thread.** Every handler runs on the GUI thread,
reached through a queued signal, while the socket thread waits. A handler that
touched the store from the socket thread would race the poller.

**A handler must not block the GUI thread.** Anything that has to reach the
cluster — a log tail, a directory listing, a download the caller asked to wait
for — returns a `Deferred` instead. The GUI thread returns immediately; the
socket thread waits on it, so a slow cluster delays one client rather than
freezing MoleditPy.

An API submission is not a second submission path: `JobApi.submit` builds a
`SubmitPreset` and calls the same `JobService.submit` the wizard calls, so
polling, chaining, auto-download and notifications are the code that was
already there. `job_manager.submit_job(request)` is that same handler, for a
plugin in this process that would otherwise talk to itself over a socket.

See [API.md](API.md) for the routes and the security model.

## Testing

| Tier | What it needs | What it proves |
|---|---|---|
| unit | pytest only | models, store, schedulers, runner, transports (fakes) |
| script execution | a real `bash`, a real PowerShell | the generated scripts' actual semantics, including the runners as live processes |
| GUI | real PySide6, offscreen | dialogs, poller timing, window lifetime |
| integration | the main app checked out as a sibling | the real `PluginContext` contract |

CI runs all four; the integration job fails deliberately if the real-context
tier skips, since a silently skipped tier is indistinguishable from a passing
one in the log.
