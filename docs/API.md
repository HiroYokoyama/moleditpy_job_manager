# The local API

Another program on this machine can submit jobs, read their state and fetch
their results, through a small HTTP API the plugin serves on `127.0.0.1`.

It is **off until you switch it on**. Nothing listens on a machine where the
plugin is merely installed.

Everything it can do is something you could do in the wizard, and it does it
the same way: a submission over the socket builds the same preset object the
wizard builds and hands it to the same service, so it is polled, chained,
downloaded and announced exactly like one you typed in.

## Contents

* [Switching it on](#switching-it-on)
* [Finding it from a client](#finding-it-from-a-client)
* [The Python client](#the-python-client)
* [The command line](#the-command-line)
* [Routes](#routes)
* [The host itself](#the-host-itself)
* [Submitting](#submitting)
* [Errors](#errors)
* [Recipes](#recipes)
* [From inside MoleditPy](#from-inside-moleditpy)
* [Security](#security)

## Switching it on

**Extensions > Job Manager > Local API...** in MoleditPy, or
**Settings... > Local API...** in the standalone Job Manager
(`moleditpy-job-manager`, see [Job Manager without MoleditPy](STANDALONE.md)).

Tick *Allow local programs to submit jobs*. The window then shows the URL and
the token a client needs, and the API starts listening immediately — and again
at every launch, until you untick it.

The port defaults to **8765**, which does not collide with the MCP Server
plugin's **7891** — the two can run side by side. A port already in use is not
an error either way: the API takes a free one instead, says which in the
window, and writes it where clients look, so nothing that discovers the API is
affected.

## Several MoleditPy windows

Instances share `~/.moleditpy/job_manager/`, so they share one API. If another
running instance already listens (its `api.json` names a live port and a
different `pid`), a second one does not start a listener: it leaves the file
alone and the settings dialog says the API is served elsewhere. A file left by
a crashed instance is ignored, since nothing answers on its port.

Reloading the plugin inside one MoleditPy closes the API the previous load was
serving before the new load starts, so the port is free again and `api.json` is
not left pointing at a socket nobody owns.

## Finding it from a client

While the API is listening it writes `~/.moleditpy/job_manager/api.json`:

```json
{
  "url": "http://127.0.0.1:8765/api/v1",
  "host": "127.0.0.1",
  "port": 8765,
  "token": "...",
  "api_version": 1,
  "pid": 12345,
  "started_at": 1786000000.0
}
```

That file is how a client finds the API without being configured. It is deleted
when the API stops, so its absence means "not running" rather than "wrong
port". The token itself lives in `api_token` beside it and survives restarts,
so a client configured once with a token keeps working.

Two environment variables skip discovery entirely, for a caller that already
knows: `MOLEDITPY_JOB_API_URL` and `MOLEDITPY_JOB_API_TOKEN`.

Every request must carry the token:

```
Authorization: Bearer <token>
```

`X-Job-Manager-Token: <token>` is accepted too, for a client where the
`Authorization` header is awkward to set.

## The Python client

`job_manager/api_client.py` is a client with no dependencies beyond the
standard library, and it imports nothing else from the plugin — copy the single
file next to your own program if that is easier than installing anything.

```python
from job_manager.api_client import JobManagerClient

client = JobManagerClient()          # discovers the running MoleditPy

job = client.submit(
    host="mycluster",
    files=["h2o.inp"],
    command="/opt/orca/orca {input} > {stem}.out",
    cpus_per_task=8,
    memory="16GB",
    fetch_globs=["*.out", "*.xyz"],
)

final = client.wait(job["id"])       # blocks until the queue is done with it
if final["state"] == "DONE":
    paths = client.download(final["id"], wait=True)["files"]
```

Several files go up with one job, and they keep the order they are listed in:
`{1}`, `{2}`, ... name them in that order, `{input}` is the first and `{all}` is
every one of them. This holds for SSH, helper and Job Server hosts alike.

```python
job = client.submit(
    host="mycluster",
    files=["opt.inp", "guess.gbw", "basis.txt"],
    command="prog {1} --restart {2} --basis {3}",
)
```

`moleditpy-job submit --host mycluster --command "prog {1} --restart {2}" opt.inp guess.gbw`
does the same from a shell. `GET /ping` states this in `files_order`.

`wait()` asks MoleditPy, not the cluster, so a short interval here costs the
cluster nothing — the plugin still polls the queue on its own schedule.

## The command line

The commands below are the same however Job Manager was installed; only the
start differs:

| Installed as | Run |
|---|---|
| `pip install moleditpy-job-manager` | `moleditpy-job ping` |
| Plugin in MoleditPy 5.3+ | `moleditpy -r job_manager ping` |
| A copy of the `job_manager` folder | `python -m job_manager.api_client ping` |

Given one of these commands, `moleditpy -r job_manager` and
`moleditpy-job-manager` open no window and do not bring up a running one. Without
a command they start the Job Monitor as before.

```bash
python -m job_manager.api_client ping
python -m job_manager.api_client hosts

python -m job_manager.api_client submit h2o.inp \
    --host mycluster \
    --command "/opt/orca/orca {input} > {stem}.out" \
    --cpus 8 --memory 16GB --fetch "*.out" --fetch "*.xyz"

python -m job_manager.api_client jobs --state ACTIVE
python -m job_manager.api_client log <job id> --lines 50
python -m job_manager.api_client wait <job id> --download

python -m job_manager.api_client host-status mybox
python -m job_manager.api_client host-ls mybox /scratch/me/run042 --depth 2
python -m job_manager.api_client host-stat mybox /scratch/me/run042/mol.out
python -m job_manager.api_client host-get mybox /scratch/me/run042/mol.out --into .
python -m job_manager.api_client force <job id>
python -m job_manager.api_client recheck <job id>
```

`wait` exits **0** when the job is `DONE` and **2** otherwise, so a shell script
can chain on it without reading the JSON. `--json` on any command prints the
raw reply instead of a summary.

And with nothing but `curl`:

```bash
TOKEN=$(python -c "import json;print(json.load(open('$HOME/.moleditpy/job_manager/api.json'))['token'])")

curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8765/api/v1/jobs
```

## Routes

Everything is under `/api/v1`. Replies are JSON objects.
`GET /ping` lists these routes too, and so does the `404` for a path that
is not one of them, so a client can find them without this page.

| Method | Path | What it does |
|---|---|---|
| `GET` | `/ping` | Version, and how many jobs and hosts there are |
| `GET` | `/hosts` | Configured hosts: id, name, target, scheduler, enabled |
| `POST` | `/hosts/{id}/queue` | Pause/resume the helper queue or update resource limits |
| `GET` | `/hosts/{id}/status` | Cores, load, memory, and the helper or Job Server queue; `?stats=0` |
| `GET` | `/hosts/{id}/files` | List any directory on the host; `?path=`, `?depth=` |
| `GET` | `/hosts/{id}/file` | Whether a path is there, its size and sha256; `?path=`, `?hash=0` |
| `POST` | `/hosts/{id}/download` | Fetch files by path from anywhere on the host |
| `GET` | `/presets` | Saved presets; `?host=` narrows to one host |
| `GET` | `/jobs` | Tracked jobs; `?state=`, `?host=`, `?name=`, `?limit=` |
| `POST` | `/jobs` | Submit a job — see below. `202` with the new record |
| `GET` | `/jobs/{id}` | One job |
| `DELETE` | `/jobs/{id}` | Stop tracking a finished job |
| `POST` | `/jobs/{id}/cancel` | Cancel it on the host |
| `POST` | `/jobs/{id}/download` | Fetch its results |
| `GET` | `/jobs/{id}/log` | Tail its log; `?lines=`, `?file=` |
| `GET` | `/jobs/{id}/files` | List its remote directory |
| `POST` | `/jobs/{id}/force` | Start a waiting helper or Job Server job now, past the queue |
| `POST` | `/jobs/{id}/priority` | Change a waiting helper or Job Server job's priority; body `{"priority": 10}` |
| `POST` | `/jobs/{id}/note` | Replace a job's note, in any state; body `{"note": "text"}`, `""` clears it. A Job Server job's note changes on the server too |
| `POST` | `/jobs/{id}/hold` | Manually hold a waiting helper or Job Server job |
| `POST` | `/jobs/{id}/release` | Remove only the manual hold; preserve After conditions |
| `POST` | `/jobs/{id}/recheck` | Look again at a `LOST` job |

`{id}` in a host route is the host's id or its name; a name with a space in it
is URL-encoded (`my%20box`), which the Python client does for you.

`?state=` takes a state name, or `ACTIVE` / `TERMINAL` for the whole group.

A job record is the stored record plus fields the client would otherwise
have to derive: `active`, `terminal`, `elapsed_seconds`, `waiting_seconds`, and
`blocked_by` (the id of a predecessor that failed and left this one unable to
start).

`display_state` and `hold_reasons` distinguish `HELD — Manual` from an After
wait. `state` remains the recorded state: `HELD` is a manual hold; an After-only
wait can still be recorded as `PENDING` or as the wrapper's `RUNNING` state.
The `?state=` filter uses that recorded state. Failed dependencies are displayed
as `BLOCKED` when applicable.

Hold and Release apply to waiting jobs in the built-in helper queue, including
forced jobs, and to waiting Job Server jobs (Job Server 0.13 or later). They do
not suspend running processes or change a dependency. Both return `409` if the
operation is unavailable or the job has already left the queue. Changes persist
on the host when the GUI closes.

On a Job Server, force run and priority are administrator operations: an account
without that role gets an error saying so. A held Job Server job does not start
even when forced; release it first. Force run there does not skip an After
condition: the job starts once the job it waits for has finished.

Python: `client.hold(job_id)` and `client.release(job_id)`.
CLI: `python -m job_manager.api_client hold JOB_ID` and
`python -m job_manager.api_client release JOB_ID`.

`/jobs/{id}/log` and `/jobs/{id}/files` reach the host, so they answer when it
does — or `504` after 120 s.

`POST /jobs/{id}/download` starts a download and returns immediately. Send
`{"wait": true}` to have the reply held until the files are on disk, which is
what a script that then reads them wants; the `files` field is where they
landed. `into` picks the folder, `names` picks individual remote files.

## The host itself

Three things an agent used to find out by submitting a throwaway job.

### How busy is it

`GET /hosts/{id}/status` asks the host once — it is not the Host Monitor's
sampling, which only runs while that window is open:

```json
{
  "host": { "id": "...", "name": "mybox", "scheduler": "shell", ... },
  "stats": { "cores": 8, "threads": 16, "load": [3.1], "loadavg": [2.9, 2.5, 2.2],
             "mem_total_mb": 64000, "mem_free_mb": 41000, "mem_used_mb": 23000 },
  "queue": {
    "kind": "helper",
    "paused": false,
    "limits": { "slots": 9999, "cores": 8, "memory": 60000 },
    "cores_in_use": 6,
    "memory_in_use_mb": 16000,
    "running": [ { "job_id": "...", "name": "opt", "cores": 6, "memory_mb": 16000 } ],
    "waiting": [ { "job_id": "...", "name": "freq", "cores": 4, "position": 1, "ahead": 0 } ]
  },
  "jobs": [ { "id": "...", "name": "freq", "state": "PENDING",
              "queue": "waiting", "position": 1, "ahead": 0 } ]
}
```

`cores` is physical cores — what the helper budgets on — and `threads` what
`nproc` reports. `waiting` is in the order the helper will start it, which is
strictly first in, first out: `ahead` is how many jobs start before that one.

`queue.kind` is `helper` on a host with the helper queue, `none` on one with no
queue at all, and `scheduler` on a cluster, whose own queue decides the order
and is not read here. On a Job Server it is `job_server`: the server's whole
queue as counts (`running`, `waiting`), its budget (`budget_cpus`,
`budget_memory_mb`, `budget_gpus`) and what is reserved (`cores_in_use`,
`memory_in_use_mb`, `gpus_in_use`). A server older than 1.10 reports 0 GPUs.
Its `stats` carry `cpu_percent` instead of `load` and `loadavg`, which a Job
Server does not report. `jobs` is this plugin's own active jobs on the host either
way.

A host whose profile has *Sample load and memory in the Host Monitor* switched off — a shared login
node — is not sampled: `stats` is `null` and `stats_skipped` says why. `?stats=0`
asks for the queue alone.

### Files anywhere on the host

```
GET  /hosts/{id}/files?path=/scratch/me/run042&depth=2
GET  /hosts/{id}/file?path=/scratch/me/run042/mol.out
POST /hosts/{id}/download   {"paths": ["/scratch/me/run042/mol.out"], "into": "/home/me/res"}
```

`files` lists a directory; at depth 1 a sub-directory ends in `/`, deeper levels
list files only, named relative to `path` (at most 4). `file` answers `exists`,
`type` (`file` or `directory`), and for a file `size` and `sha256` — `?hash=0`
skips the digest for a file too large to read for it.

`download` fetches each named file under its own name. With no `into` they go
to a new dated folder under the download directory. A local file that is
already there is not replaced unless `overwrite` is `true`; it, a missing file,
and a directory are listed in `skipped` with the reason, and the rest are still
fetched. The reply waits for the transfer, up to 30 minutes.

These read anything your account on the host can read — the same reach as
`ssh` to it, which is what they use.

### Starting a small job ahead of the queue

On a host where this plugin keeps the queue (no scheduler), a short check does
not have to wait behind hours of work. `"force_run": true` on `POST /jobs` starts
the job as soon as it reaches the host; `POST /jobs/{id}/force` does the same for
one already waiting. Either way it starts past the job limit, the core and
memory budgets and everything queued before it, and even while the queue is
held. The helper counts it as running from then on, so what waits behind it
waits for its cores too; nothing already running is touched.

It is refused (`400` on submit, `409` on force) on a cluster, whose scheduler
decides its own order; together with `after_job` or `start_after`, which ask the
job to wait; and for a job chained behind one that has not finished.

### A job that finished but reads LOST

`LOST` means the queue stopped listing the job and its exit-code file was not
there. Either can be momentary — a networked filesystem that has not shown the
file yet — so `POST /jobs/{id}/recheck` asks again:

```json
{ "previous_state": "LOST", "state": "DONE", "changed": true, "rc": 0,
  "sentinel": "0", "runner_status": "0", "files": ["mol.out", "job.log"], "job": {...} }
```

It asks the queue, reads the exit-code file, and on a helper queue the exit code
the helper recorded in its own directory. A job found finished is treated as if
a poll had just found it — announced, and downloaded if it was set to be; one the
queue still lists goes back to being polled. With no evidence it stays `LOST`,
and `sentinel`, `runner_status` and `files` say what was looked at.

On a helper queue the routine poll already does this second read before calling
a job `LOST`, so there it should rarely be needed.

## Submitting

`POST /api/v1/jobs`. `host` is required, and so is **one of** `command` or
`preset` — a submission with neither is refused rather than defaulting, because
the default command template names one particular program and running it on
somebody's input by accident is worse than an error.

```json
{
  "host": "mycluster",
  "name": "water opt",
  "files": ["/home/me/h2o.inp"],
  "command": "/opt/orca/orca {input} > {stem}.out",
  "cpus_per_task": 8,
  "memory": "16GB",
  "walltime": "24:00:00",
  "queue": "compute",
  "modules": ["orca/5.0.4"],
  "fetch_globs": ["*.out", "*.xyz"],
  "auto_download": true
}
```

| Field | Meaning |
|---|---|
| `host` | Host id, or its name as shown in the Hosts dialog |
| `files` | Local input files to upload with this one job, in order: `{1}` `{2}` ... name them as listed, and the first is what `{input}` names |
| `command` | The command line. `{input}`, `{stem}`, `{1}` `{2}` ..., `{all}` are substituted |
| `preset` | A saved preset on that host, by name or id, instead of the fields below |
| `name` | Job name; defaults to the input's filename |
| `queue`, `account`, `walltime` | Passed to the scheduler |
| `nodes`, `ntasks`, `cpus_per_task`, `memory` | The resource request |
| `gpus` | NVIDIA GPUs, default 0: SLURM `--gres=gpu:N`, PBS `ngpus=N`, reserved and pinned through `CUDA_VISIBLE_DEVICES` by the helper queue and Job Server 1.10+. More than a helper host's typed-in GPU budget is refused |
| `priority` | Helper queue only: integer −1000 to 1000, default 0. Higher runs first; ties keep submission order |
| `modules`, `pre_commands`, `extra_directives` | Added to the generated script |
| `submit_options` | Extra arguments for the submit command (`qsub <these> script`), after the host's own |
| `fetch_globs` | What to bring back |
| `auto_download` | Fetch the results automatically when it ends |
| `remote_dir` | Run in a directory already on the host, uploading nothing |
| `remote_input` | The input inside `remote_dir`, when there is one |
| `relay_source_dir`, `relay_filenames` | Copy named relative files from a directory on the same host at job start; use `after_job` if its producer is running. Unsupported on Job Server hosts |
| `after_job` | Chain behind this job id, on the same host |
| `chain_any` | Chain on the predecessor *ending*, not on it succeeding |
| `note` | Free text kept with the job, up to 2000 characters. A Job Server (1.8 or later) receives it too and shows it in its job lists and shared queue, to everyone signed in there; for an older one the job fails before uploading, with an error saying so (the submit call itself still returns the UPLOADING record) |
| `start_after` | Hold until then: an epoch second, or `2026-01-31T18:30` |
| `force_run` | Start it now, ahead of the queue — see [above](#starting-a-small-job-ahead-of-the-queue) |
| `force_after_previous` | With `force_run` on a helper host, wait for the previous forced job to end (even if it fails); default false |

Naming a `preset` and a field together is fine: the field wins, and the stored
preset is not modified.

The reply is `202` with the job record. Submission itself continues in the
background, so the record comes back `UPLOADING` and reaches the queue a moment
later — poll `GET /jobs/{id}`, or use the client's `wait()`.

`files` are read by MoleditPy off this machine's disk, so a relative path is
resolved against *MoleditPy's* working directory, not the caller's. The Python
client makes them absolute for you; anything else should send absolute paths.

## API feature audit (3.6.4)

`after_job` was already supported by HTTP `POST /jobs`, Python
`submit(after_job=...)`, and CLI `submit --after JOB_ID`. It is a submission
field, so it has no separate route. `GET /ping` now includes `submit_fields`
so clients can discover it and the other submission options.

New execution controls: remote file relay and host queue writes. The CLI also
now exposes `--extra-directive`, which HTTP already accepted.

```python
client.configure_queue("myhost", paused=True)
client.configure_queue("myhost", paused=False)
client.configure_queue("myhost", max_concurrent=2, runner_cores=8, runner_memory_mb=16384)
client.submit(host="myhost", files=["/data/next.inp"], command="mycommand {input}",
              after_job=previous_id, relay_source_dir="/scratch/previous",
              relay_filenames=["result.xyz"])
```

```bash
python -m job_manager.api_client host-queue myhost --pause
python -m job_manager.api_client host-queue myhost --resume
python -m job_manager.api_client host-queue myhost --max-concurrent 2 --cores 8 --memory-mb 16384
python -m job_manager.api_client submit next.inp --host myhost --command 'mycommand {input}' --after JOB_ID --relay-source-dir /scratch/previous --relay-file result.xyz
```

`POST /hosts/{id}/queue` accepts either `paused` (a JSON boolean) or one or more
of `max_concurrent`, `runner_cores`, `runner_memory_mb` (nonnegative integers).
Send pause and limit changes separately. Only enabled built-in helper hosts
accept queue writes; other backends return `409`. Running jobs continue.
The reply waits for the host. Limits are saved to the host profile after success
and apply to future submissions too. Zero retains the helper's existing meaning
(no slot cap; automatic core/memory budget). Host responses include these limits.
Transfer errors return `502`; a timeout returns `504`.

Relay copies files inside the generated host script after its wait conditions.
It does not resolve `[prevfile]` tags in local input contents; send inputs with
final filenames already filled in. Relative relay paths may contain subdirectories
but cannot escape the new job directory.

| GUI capability | HTTP coverage |
|---|---|
| After job/time, continue after failure, forced chain | Existing `after_job`, `start_after`, `chain_any`, `force_after_previous` submission fields |
| Hold/release, priority, force, cancel, recheck | Existing job action routes |
| Logs, results listing/download, host files/status | Existing read/download routes |
| Remote file relay, queue pause/resume and budgets | Added in 3.6.4 |
| Resubmit wizard, batch wizard | Submit new jobs using `/jobs`; no wizard or batch-specific endpoint |
| `[prevfile]` input editing, result viewers, molecule import | GUI operations; caller prepares inputs and reads downloaded files |
| Host/preset creation, credentials, preferences, job-list open/save/convert/archive, manual refresh | No HTTP endpoint; configured or operated through the GUI |

## Errors

An error is a JSON object with the status and a sentence written to be shown to
a person as it is:

```json
{ "error": "No host called 'nowhere'. Known hosts: mycluster, mydesktop", "status": 404 }
```

| Status | When |
|---|---|
| `400` | The request is wrong: a missing field, a bad type, a file that is not there |
| `401` | No token, or the wrong one |
| `403` | The request carried a web page's `Origin` |
| `404` | No such route, host, preset or job |
| `405` | The right path, the wrong method |
| `409` | The request makes no sense here: a disabled host, a finished job to cancel, a job still uploading or downloading, a download already running, a job that cannot be forced, a re-check of a job that is not `LOST` |
| `413` | The body is over 1 MB |
| `500` | A bug — the message is the exception, and the details are in MoleditPy's log |
| `503` | MoleditPy did not handle the request within 30 s |
| `504` | The host did not answer within 120 s |

## Recipes

### Submit one input and wait for the result

```python
from job_manager.api_client import JobManagerClient

client = JobManagerClient()

job = client.submit(
    host="mycluster",
    files=["/data/h2o.inp"],
    command="/opt/orca/orca {input} > {stem}.out",
    cpus_per_task=8,
    memory="16GB",
    fetch_globs=["*.out", "*.xyz"],
)

final = client.wait(job["id"])
if final["state"] != "DONE":
    raise SystemExit(f"{final['name']} {final['state']}: {final['last_error']}")

paths = client.download(final["id"], wait=True)["files"]
```

`auto_download` follows the preset (or the field, when given). With it on, the
results are usually already on disk by the time `wait()` returns —
`download(wait=True)` is what makes that certain before the next line reads
them, and what fetches them when it is off.

### A batch, running one after another

```python
previous = None
for path in inputs:
    previous = client.submit(
        host="mycluster",
        files=[path],
        command="/opt/orca/orca {input} > {stem}.out",
        after_job=previous["id"] if previous else "",
        chain_any=True,          # carry on even if one of them fails
    )
```

Each job waits for the one before it, using the scheduler's own dependency
flag — the chain holds with MoleditPy closed. Without `chain_any`, a failure
stops everything behind it (and the monitor says so).

Submitting them all at once instead, with no `after_job`, lets the queue decide
the order; on a machine with no scheduler the plugin's own runner still limits
how many run together.

### Work already staged on the cluster

Nothing to upload — name the directory and the input inside it:

```python
client.submit(
    host="mycluster",
    remote_dir="/scratch/me/run042",
    remote_input="mol.inp",
    command="/opt/orca/orca {input} > {stem}.out",
)
```

### Watch a job while it runs

```python
job = client.job(job_id)
print(job["state"], job["elapsed_seconds"])
print(client.log(job_id, lines=40))       # the tail of its log
print(client.files(job_id))               # what is in the job directory
```

### From a shell, with no Python client

```bash
API=$HOME/.moleditpy/job_manager/api.json
URL=$(python  -c "import json,sys;print(json.load(open('$API'))['url'])")
TOKEN=$(python -c "import json,sys;print(json.load(open('$API'))['token'])")
AUTH="Authorization: Bearer $TOKEN"

JOB=$(curl -s -H "$AUTH" -H 'Content-Type: application/json'     -d '{"host":"mycluster","files":["/data/h2o.inp"],
         "command":"/opt/orca/orca {input} > {stem}.out"}'     "$URL/jobs" | python -c "import json,sys;print(json.load(sys.stdin)['job']['id'])")

curl -s -H "$AUTH" "$URL/jobs/$JOB"
```

Or let the shipped command line do it, which is the same thing with the
discovery and the polling already written (`moleditpy-job` or
`moleditpy -r job_manager` in place of `python -m job_manager.api_client`, as
installed):

```bash
python -m job_manager.api_client submit /data/h2o.inp     --host mycluster --command "/opt/orca/orca {input} > {stem}.out" --wait
```

### Handling failure

```python
from job_manager.api_client import JobApiError

try:
    job = client.submit(host="mycluster", files=[path], command=command)
except JobApiError as exc:
    # exc.status is the HTTP status; the message is written to be shown as it is.
    print(f"could not submit ({exc.status}): {exc}")
```

A job that ran and failed is not an error here — it comes back with
`state == "FAILED"`, `rc` set to the exit code, and `last_error` explaining what
the plugin saw.

## From inside MoleditPy

A plugin running in the same process should not go out over a socket to reach
the process it is already in. `job_manager.submit_job(request)` takes the same
dict as `POST /jobs` and returns the same job record, raising
`job_manager.api_core.ApiError` for anything it cannot serve. It must be called
on the GUI thread.

```python
import job_manager

job = job_manager.submit_job({
    "host": "mycluster",
    "files": [path],
    "command": "/opt/orca/orca {input} > {stem}.out",
})
```

`job_manager.submit_file(paths)` is the older handoff and does something
different on purpose: it opens the wizard *prefilled*, so the user chooses the
host and confirms. Use that when a person is present, and `submit_job` when one
is not.

## Security

See [SECURITY_MODEL.md](SECURITY_MODEL.md) for the plugin as a whole. What is
specific to the API:

* **It is off by default**, and starts only after you switch it on.
* **It binds `127.0.0.1` and nothing else.** The bind address is not
  configurable; there is no setting that puts this on a network.
* **Every request needs the token.** It is 32 random bytes, generated on first
  use and stored in `~/.moleditpy/job_manager/api_token`, mode `0600` on
  Unix — on Windows the file inherits the directory's ACL, which is the user's
  own profile directory.
* **Any program running as you can read that token**, and can then submit to
  your clusters exactly as you could. That is the actual trust boundary: this
  is a convenience for programs you run, not a sandbox around them.
* **A request carrying a browser `Origin` is refused.** A page on any site can
  make your browser POST to `127.0.0.1`; it cannot read the token or the reply,
  but a blind submission would still be a job submitted.
* **New token** in the Local API window invalidates every client using the old
  one — that is the revocation, and unticking the box is the off switch.
