# Changelog

Compiled from the GitHub release notes, pull requests and git history. Dates
are those of the GitHub releases.

Bugs that produced wrong results without any visible error are marked
**Wrong results**, with the versions they affected and what to redo.

## 3.24.9 — 2026-12-27

### Changed

- The job counter in MoleditPy's status bar stays visible with no active job,
  as a grey **Jobs: none**; clicking it opens the monitor. **Settings...**
  still hides it.
- The description in the Plugin Installer is shorter.

## 3.24.8 — 2026-12-26

### Fixed

- A job started with **Force** on a Linux, macOS or WSL host could, rarely, be
  taken for a finished one at the moment it started. It was then moved out of
  the queue without having run and was not reported as done, or it ran without
  being counted against the limits. The helper now looks at the job again
  before it retires it. A helper that is already running on a host keeps the
  old behaviour until its queue is empty.

## 3.24.7 — 2026-12-26

### Fixed

- **File Browser** on the toolbar and under **Tools** was greyed out when every
  host was a Job Server, although it can browse one.

## 3.24.6 — 2026-12-23

### Wrong results

- **Wrong results** (up to 3.24.5): a result with the same name as an uploaded
  input was reported as downloaded although it was not. An ORCA optimisation of
  `mol.inp` that reads `mol.xyz` writes the optimised geometry to `mol.xyz`, and
  **Job Files** opened the starting geometry. The host's file is now saved as
  `mol.result.xyz` when it differs; the input is never overwritten. The same
  held for an updated Gaussian `.chk`. Redo: anything that used such a file as
  the result of the job; download it again.
- **Wrong results** (up to 3.24.5): an input changed between **Submit** and its
  upload ran in its changed form, for a job that waited for other transfers or
  for its predecessor. The inputs are now copied when **Submit** is pressed.
  Above 64 MiB together they are compared instead, and a changed one stops the
  submission. Check jobs whose input was edited right after submitting.
- **Wrong results** (up to 3.24.5): jobs that downloaded into one folder
  replaced each other's record and exit code, and **Rebuild from Folder** gave
  all outputs to the last one, so a failed job could read DONE. Both files now
  carry the job id. A folder downloaded earlier keeps the mix-up until its jobs
  are downloaded again.

### Other fixes

- A failed file transfer is shown with the file and the reason, and the job is
  not counted as downloaded. A large download no longer stops at ten minutes
  while it is still making progress, and an upload gets time for its size.
- Input `job.gjf`, `job.com` or `job.inp`: the output `job.log` is downloaded.
  It had the name of the wrapper's log, which now steps aside.
- NWChem memory is multiplied by the number of processes; it is per process.
  `memory total 4000 mb` with 8 tasks requested 4000 MB instead of 32000 MB.
- SGE: `h_vmem` is the memory divided by the slots of a `-pe` line, because SGE
  counts it once for each slot. More than one core without a `-pe` line asks
  before submitting. On a site that defines `h_vmem` for the whole job, enter
  the total times the slots.
- Job Server hosts: the built-in CP2K, GAMESS, NWChem, Quantum ESPRESSO and
  VASP templates start one process for each reserved CPU instead of one.
  Commands saved earlier are not changed.
- Changing the Remote root or Queueing of a host with unfinished jobs asks
  first, because those jobs then read LOST.
- Cancelling a job that has just finished leaves its result alone: it is shown
  as it ended and downloaded.
- A job that a Job Server no longer shows to this account is marked LOST with
  the reason and no longer stops the updates of the other jobs.
- A failed `squeue` or `qstat` no longer marks all running jobs LOST when the
  login files print something.
- A job queued while its helper could not be started stays in the list as
  waiting, with a message, instead of FAILED. Submitted again, it ran twice.
- Hosts without a queue: a finished job no longer stays RUNNING when another
  process has its process id after a reboot.
- A commented `# %pal` line in an ORCA input is not read, and linked files are
  listed with **Download every output file**.

## 3.24.5 — 2026-12-23

- **Wrong results** (up to 3.24.4): **Job Files** of an older job opened the
  output of a newer one. Results go beside the input by default, so running the
  same file name again replaces `mol.out`, and the older job still showed it as
  "Local". It now offers its own file from the host, and opening that file
  leaves the newer result where it is. A download that was changed afterwards
  is marked "Local (changed since download)" when the host no longer has it.
  Redo: any comparison made by opening an older job after the same file name
  was run again; check the method line in the output.
- The input's cores are no longer multiplied by *Tasks*. `%pal nprocs 8` next
  to a preset with 8 tasks requested 64 cores (`--ntasks=8 --cpus-per-task=8`,
  `ppn=64`); it now requests 8. The cores are shared among the tasks, also when
  *Tasks* is changed afterwards and in a batch. A number that the tasks cannot
  share evenly is rounded up, and the wizard says so.
- ORCA inputs on a SLURM host request their cores as tasks: `--ntasks=8`
  instead of `--ntasks=1 --cpus-per-task=8`, which gave ORCA's own `mpirun` one
  slot ("not enough slots available"). *Tasks* typed by hand are kept.
- Windows (PowerShell) hosts: jobs start when the path of the job folder
  contains a space, such as a user name with a space. They stayed PENDING with
  the helper queue and read LOST without it.
- Remote Windows hosts: the helper queue starts with the default Remote root
  `~/moleditpy_jobs`. Jobs stayed PENDING unless the root was an absolute path.

## 3.24.4 — 2026-12-22

- Clicking another column header in the Job Monitor table now sorts in
  descending order first (matching the default `No.` descending view) instead
  of ascending, while clicking the active column continues to toggle.

## 3.24.3 — 2026-12-21

- Reject unknown CLI subcommands, unknown flags, and malformed `--tray`
  arguments in `job_manager/__main__.py` via `argparse` (exit code 2) instead
  of falling through to the GUI launch path and bringing a running Job Manager
  window to the front.

## 3.24.2 — 2026-12-20

- Release the Local API port before dropping the instance beacon when a tray or
  standalone Job Manager stops for handoff, so a newly started MoleditPy binds
  the Local API immediately without waiting for the 5-second fallback timer.
- Reopen the Job Monitor in MoleditPy when taking over from a tray process that
  currently had the Job Monitor window open.

## 3.24.1 — 2026-12-20

- Keep the Job Monitor's state filter (`All jobs`, `Running`, etc.) and table
  sort column/order across window close/reopen, plugin reloads, and process
  handoffs (`MoleditPy` <-> tray / standalone) without writing a file to disk;
  quitting the Job Manager completely resets them to the defaults.

## 3.24.0 — 2026-12-20

- Waiting Job Server jobs can change or clear their `After job` dependency
  (including `chain_any`) after submission. Requires Job Server 1.13.0 or
  later (`edit_dependencies` capability); older servers show an update hint.
  - Monitor: `Change After Job...` in the Jobs right-click context menu and
    job actions menu.
  - API & CLI: `POST /api/v1/jobs/{id}/dependency`,
    `JobApiClient.set_dependency(...)`, and `after <job_id> [after_job] [--chain-any]`.
  - Polling syncs `after_job` / `chain_any` changes made on the server.

## 3.23.0 — 2026-12-17

- The API states that several input files go up with one job and keep the
  order they are sent in, so `{1}` `{2}` ... name them as listed and
  `{input}` is the first. `GET /ping` reports it in `files_order` and
  `command_placeholders`, and `docs/API.md`, the client's docstring and
  `moleditpy-job submit --help` show a multi-file example. A script or AI
  agent reading only the single-file examples concluded multi-file
  submission was not possible.
- A job being submitted was numbered No. 1 in the job monitor while its
  files uploaded, then jumped to the end of the list once the scheduler
  accepted it. It is now numbered last from the start.

## 3.22.5 — 2026-12-15

- **Wrong results:** with a chain or slot limit in force, a job relaying
  files from a source that was still running could start before the source
  finished, because only the chain predecessor was waited for. It then read
  the source's files half written. The submission now joins the source's
  lane or waits on it directly, and refuses when it can do neither.
  Affected: versions before 3.22.5. Redo: rerun relayed jobs whose source
  was still running when they started.
- **Wrong results:** a GAMESS input with `MWORDS` was booked as the memory
  of the whole job, though `MWORDS` is per compute process, so a
  multi-process run asked the scheduler for a fraction of what it used.
  GAMESS inputs are no longer read for memory; the preset's figure applies.
  Psi4's `KiB`/`MiB`/`GiB`/`TiB` units are now understood. Affected:
  versions before 3.22.5. Redo: check the memory of GAMESS jobs submitted
  without a preset figure.
- A template's fetch patterns were never applied to the submission window.
- macOS: the OpenSSH ControlPath is kept inside the Unix socket length
  limit. Before, a user@host:port of about 28 characters or more made every
  connection, submission, poll and transfer fail with "ControlPath too long".
- Cancelling a job that other jobs wait on no longer raises AttributeError
  in the job monitor.
- A shared host file (`.pmejhst`) can no longer run commands on the
  importing computer: ssh options that run or load something locally and a
  jump host starting with "-" are refused, and a host with login commands or
  a local or WSL backend is listed for confirmation and imported switched
  off.
- Helper queues: a job in done/ with no exit code is reported LOST instead
  of staying RUNNING for ever; a second helper is never started while the
  first is still writing its lock; cancelling the middle of a chain releases
  the jobs kept behind it first, by marker, so they neither fail nor run
  twice; Cancel no longer kills a process that reused an ended job's pid.
- Windows hosts: file sweeps are split so a command never exceeds cmd.exe's
  8191-character limit (polling stopped for good once about ten jobs had
  ended); PowerShell writes UTF-8 for every command, scripts are uploaded
  with a byte order mark, every write and removal uses `-LiteralPath`,
  typographic single quotes are doubled, a command stops when its directory
  cannot be entered, and a file whose name starts with a dash can be
  relayed.
- The web monitor is published on its own tailnet HTTPS port (the same
  number as its local port, 8770 by default) instead of 443, where a Job
  Server on the same machine is published, and Unpublish withdraws only
  that port. Whether it is published is read from Tailscale when the dialog
  opens.
- Switching to another job list, rebuilding it or clearing it is refused
  while an upload or download runs, instead of losing the transfer's record.
- known_hosts patterns match the way ssh does (`[myhost]:2222`), and a host
  behind a jump host is sent to a terminal to accept its key.
- Job Server: a download on a file system without hard links no longer
  stops, a `.pmejdb` on a UNC share or a file system without hard links
  opens, an invalid server URL no longer traps the Hosts dialog, holding a
  job the server already deleted says so, and the bundled client is
  refreshed from Job Server 1.10.3 so a file a running job is still writing
  can be downloaded.
- Local API: transport errors are reported as API errors, an `api.json`
  left by a dead process is no longer trusted, and a bridge timeout no
  longer answers 503 while the call goes on.
- Text and tail windows keep a file's encoding, save through a symbolic link
  without replacing it, and pick the file whose full path matches. CSV
  export guards against formula injection and a `.csv` name writes CSV.
- Smaller fixes: queue ID sorting, queue position and COMPLETING counted as
  running, numeric preferences saved as strings, note history entries,
  duplicate template names, folder scans with a malformed record, the
  Hosts dialog asking before Add drops unsaved edits, the Host Monitor
  history across a card rebuild, the uptime load average in the C locale,
  wsl.exe messages in any encoding, an SSH login failure that mentions
  known_hosts, the tray menu, and Web Monitor settings after a failed
  autostart.
- Tests no longer touch the real home directory, and many that could pass
  without checking their claim now fail when they miss it.

## 3.22.4 — 2026-12-14

- Starting MoleditPy while a standalone Job Manager monitor is running now
  closes the standalone, takes over tracking, and reopens the monitor inside
  MoleditPy, as it already did for the background tray process. Before, both
  tracked the same jobs and fought over the local API (8765) and web monitor
  (8770) ports.

## 3.22.3 — 2026-12-14

- A new submission now starts from the host's starred (★ Default) preset
  by default: `submit_start_from` defaults to "default" instead of "empty",
  so starring a preset is enough to make it the initial form. Hosts without
  a starred preset still open on an empty form, and a saved
  "New submission starts from" choice is unchanged.

## 3.22.2 — 2026-12-14

- Metadata release: added CITATION.cff so Zenodo records list the
  correct author. No code or behaviour changes.

## 3.22.1 — 2026-12-13

- Host Monitor: long transport or connection error messages in a host card's header now elide to fit the card width (with the full message preserved in the tooltip and plain-text rendering for `<...>` errors) instead of widening the card and pushing neighbouring cards off-screen.

## 3.22.0 — 2026-12-13

- Shareable host profiles (`.pmejhst`): **Hosts... → Export...** and **Import...** export and import a host profile together with its optional saved presets as plain UTF-8 JSON. Local-only paths and auth material (`key_path`, `equal_path`, `server_id`, `server_key_path`, `server_ca_file`) are always omitted on export and ignored on import.
- `{{ASK}}` placeholders in `.pmejhst` files: `{{ASK}}`, `{{ASK:Label}}`, and `{{ASK:Label|default}}` prompt the importer once in a single dialog and substitute the entered value everywhere the same label appears across the host and bundled presets. Blank fields stay blank without prompting, and shell variables (`$USER`) and command tags (`{input}`) are left untouched.
- Added a ready-to-import ISCT TSUBAME 4.0 example bundle (`docs/examples/isct-tsubame.pmejhst`).

## 3.21.3 — 2026-12-13

- Submit window: clicking **Save** when `(new preset)` is selected now asks for the preset name (pre-filled with the job name) instead of silently saving the preset under the job name. Updating an already-selected preset still overwrites it directly.
- Documentation: added English and Japanese setup guides for ISCT TSUBAME 4.0 (`docs/ISCT-TSUBAME.md`, `docs/ISCT-TSUBAME-JP.md`).

## 3.21.2 — 2026-12-09

- The helper queue (bash and PowerShell) honours a request for 0 CPUs, as a Job Server already did. Such a job reserves no cores and starts even while every core is taken; a GPU job with 0 CPUs still waits for its GPU. Before, 0 was counted as one core, so a GPU job or a job that only waits sat behind a calculation holding the whole machine. Entries without a core count still mean one core.

## 3.21.1 — 2026-12-09

- The local API and `moleditpy-job submit --gpus N` can request NVIDIA GPUs, as the submit window's GPUs field does. `/ping` lists `gpus` among the submit fields. As in the submit window, a request above a helper host's typed-in GPU budget is refused. A Job Server 1.10 or later reserves them, and an older one refuses before anything is uploaded.
- The API's host status for a Job Server reports its GPU budget and how many are reserved (`budget_gpus`, `gpus_in_use`).

## 3.21.0 — 2026-12-09

- NVIDIA GPUs can be requested. A preset gains a GPUs field: SLURM gets `#SBATCH --gres=gpu:N`, PBS gets `ngpus=N` on its nodes line, and a Job Server 1.10 or later reserves them (an older server refuses the request before anything is uploaded).
- The helper queue on hosts without a scheduler (bash and PowerShell) treats GPUs as a third budget beside cores and memory. A host's "GPUs available" is set or detected under Hosts...; a job waits until enough GPUs are free and is pinned to them through `CUDA_VISIBLE_DEVICES`, while a forced job shares busy ones. A job that asks for none is not pinned. The submit window refuses a GPU request larger than the host's or the server's budget.
- Host Monitor shows NVIDIA GPU use in purple, as a meter with the mean of every GPU and as a history graph, on hosts that have one. View > Show GPUs turns the display off; sampling is unchanged.
- The web Host Monitor uses the desktop window's colours: CPU green, memory blue and GPU purple, one colour per bar instead of turning amber and red with the value. It shows the GPU bar too, following the same Show GPUs setting.

## 3.20.1 — 2026-12-08

- Submit window: an input file dropped or picked from disk now fills Memory and CPUs even when it was saved with a byte-order mark (Notepad and many Windows editors) or as UTF-16 ("Unicode"). Before, a `%maxcore` or `%nprocshared` on the first line of such a file was missed, so the job was queued without that request.
- Gaussian `%CPU=` lists (`0-7`, `0-3,8-11`, `0-14/2`) are counted as cores; `%nprocshared` still takes precedence.
- ORCA `%maxcore=2000` and `nprocs = 8` spellings are read as well as the space-separated forms.

## 3.20.0 — 2026-12-05

- Job records: every job folder gets a `.moleditpy_job.json` record beside the sentinel file, holding the job's settings, its host (without credentials), its submitter, the note history and a history of what happened to it. It is written at submission and updated on finish, download, cancel and note changes. Every download also brings the record and the sentinel along, whatever the fetch patterns say.
- Jobs can be rebuilt from a folder of records (Rebuild from Folder) or restored from a host (File > Restore from Host...), reading both the manager's records and a Job Server's `.moleditpy_server_job.json`, and File > Write Job Records... writes records for the jobs in any list, archives included.
- For Job Server submissions the client record is uploaded with the inputs, built from the job as submitted, so a retried submission hashes the same.
- Download results automatically is now off by default.
- The bundled agent skill documents the result analyzer command-line options.

## 3.19.1 — 2026-12-04

- Maintenance release; the release notes list no functional changes.

## 3.19.0 — 2026-12-02

- Job notes: a job can carry a note, set at submission and edited later in any state. Notes appear in the Submit window and the job list, and are available through the local API, the `moleditpy-job` command line and Job Server hosts (which store the note in the job's spec and log every change). A note's history is kept with the job. (by @YRyota-lab)

## 3.18.5 — 2026-12-02

- PySide6-Essentials 6.12.x is accepted as a dependency, except 6.12.0.

## 3.18.4 — 2026-11-27

- Submit window: disabled hosts are left out, and the window says when the default (starred) preset applies.

## 3.18.3 — 2026-11-25

- Output files are ranked by extension first, with depth ordering only files of the same kind, so the main results sort ahead of nested files of other types.

## 3.18.2 — 2026-11-25

- "Tail Log" is renamed to "Log" and moved right in the file window; the double-click target is tinted so it is easier to spot.

## 3.18.1 — 2026-11-25

- File lists show the Tail File and Download folders first, and folders start closed.

## 3.18.0 — 2026-11-25

- File lists can be sorted by clicking their headers; folders are listed first and start closed.
- On a Job Server host, the submit window says that a zero resource request (0 CPUs, 0 memory) reserves nothing and starts at once.

## 3.17.1 — 2026-11-24

- An agent skill for the `moleditpy-job` script command line is bundled, so an AI agent can drive the running manager's local API without guessing its calling convention.
- The documentation says that forcing a job on a Job Server needs the administrator role.
- The README's long sections moved into `docs/`, leaving summaries behind.

## 3.17.0 — 2026-11-22

- The script command line is reachable through the plugin entry point: `moleditpy -r job_manager ...` dispatches the `moleditpy-job` subcommands to the running manager and only opens the GUI when no command is given.

## 3.16.3 — 2026-11-20

- Local API: when the instance serving the local API exits, another instance takes over, so the command line keeps working across restarts and hand-offs.

## 3.16.2 — 2026-11-20

- A Job Manager window taken over from another instance stays open across a plugin reload.

## 3.16.1 — 2026-11-20

- **Wrong results**: a job's results are fetched when it ends even if its files were already downloaded while it was still running. Before, the mid-run download could leave the earlier, incomplete set of files in place as if it were the final result.

## 3.16.0 — 2026-11-19

- Submit: templates are scoped per host, submit defaults live under Settings > Submit, and several download problems were fixed.

## 3.15.0 — 2026-11-19

- Reload List takes in Job Server jobs that were submitted elsewhere — from another client or the server's web page — so they appear in this manager's list like its own.

## 3.14.4 — 2026-11-19

- Secondary text is readable on Linux again, and the submit wizard opens when no preset exists.

## 3.14.3 — 2026-11-18

- Submit form: presets can be deleted, input files are numbered, and several form problems were fixed.

## 3.14.2 — 2026-11-18

- Hosts can be reordered in the host list.

## 3.14.1 — 2026-11-18

- `moleditpy -r job_manager` answers `--help` instead of opening a window, and the entry point is documented.

## 3.14.0 — 2026-11-17

- **Wrong results**, 2.6.0 to 3.13.3: files downloaded from a Job Server are verified against the server's X-SHA256 digest. Before, a corrupted or incomplete download was accepted with no check, so a damaged result file looked exactly like a good one.

## 3.13.3 — 2026-11-17

- Job Server jobs waiting for a free slot are shown as QUEUED.

## 3.13.2 — 2026-11-13

- The job table can be filtered by state.

## 3.13.1 — 2026-11-13

- Job Server hosts show their API status, and the wording for hold, force and priority on server jobs was clarified.

## 3.13.0 — 2026-11-13

- Queue controls for Job Server jobs: a waiting server job can be held, released, force-run and reprioritised from the manager, and you can sign out of a Job Server host.

## 3.12.0 — 2026-11-12

- You can sign in again to a Job Server host without deleting and recreating the host.

## 3.11.1 — 2026-11-11

- Host key trust and known_hosts handling were fixed, and a single-instance launch lock keeps a second launch from opening a competing manager.

## 3.11.0 — 2026-11-11

- The job list shows how many Job Server jobs are waiting ahead of a job.

## 3.10.1 — 2026-11-11

- A loading window is shown while signing in to a Job Server.

## 3.10.0 — 2026-11-11

- The Host Monitor shows Job Server usage, and the File Browser shows host files beside the downloads.

## 3.9.4 — 2026-11-05

- Secure Job Server folders are supported, and Host Monitor visibility is kept in sync between windows.

## 3.9.3 — 2026-11-05

- A job's File Browser can be opened without downloading or mirroring its files first.

## 3.9.2 — 2026-11-05

- Login commands run on Job Server hosts, as they already did on SSH hosts.

## 3.9.1 — 2026-11-05

- The host form puts Backend first, hides the rows the chosen backend does not use, and shows the CA fingerprint.

## 3.9.0 — 2026-11-05

- Local CA setup for Job Server hosts, and Host Monitor visibility options.

## 3.8.3 — 2026-11-05

- Job Server hosts can use trusted-LAN HTTP, enabled separately for each host; existing profiles keep their HTTPS policy. The opt-in applies consistently to sign-in and device registration, connection tests and later connections, is restricted to private IPv4/IPv6 literal addresses, bypasses HTTP environment proxies and refuses redirects. HTTP sends passwords, tokens and job contents unencrypted — use it only on a trusted LAN; HTTPS remains recommended.

## 3.8.2 — 2026-11-05

- The File Browser lists one folder at a time and shows a loading window while a folder loads, so a large remote tree no longer blocks the window.

## 3.8.1 — 2026-11-05

- The File Browser can browse a host's remote root, and the text window's buttons were tidied.

## 3.8.0 — 2026-11-05

- The file text viewer is now an editor: File > Edit Mode (Ctrl+E) makes a file editable and Ctrl+S overwrites it; outside Edit Mode Ctrl+S stays Save As, so a stray key press cannot overwrite a result. A file keeps its encoding, byte order mark and line endings, which can be chosen for saving or reread as another encoding, and unsaved changes ask before closing, reloading or leaving Edit Mode. The editor adds New, Open, Print, Replace, Go to Line, line numbers and zoom.
- Drag and drop never accepts a file as a move. A Shift-drag from Explorer proposed a move, which told Explorer the original could be deleted, so files dropped that way — the documented way to make one job — vanished from their folder. Every drop now states a copy, and a source that offers only a move is refused. The file browser also lists Open in Text Viewer before Open in MoleditPy.

## 3.7.0 — 2026-11-05

- Dropping several files opens one submit wizard per file, each with its own command, instead of silently ticking "Submit each file as its own job" and giving every file the same command — a checkpoint dropped with its input was submitted as a calculation of its own. More than ten files asks first; holding Shift keeps the files as one job, with the likeliest input first. Files dropped on an open wizard join that wizard's job rather than opening further windows.
- The input ranking no longer leaves NWChem, Psi4, MOPAC, PySCF and ORCA source files behind a structure file, which would have made the .xyz the {input}.
- Drops no longer run the wizard inside the drop event, which froze Explorer until the wizard closed; wizards open after the drop returns and are no longer modal.

## 3.6.4 — 2026-11-05

- The local HTTP API exposes the file relay and the helper queue controls: submission fields (including the existing after_job support) are advertised, host queue writes are validated, and remote files can be relayed through the API and the CLI. The documentation covers which operations the GUI and the API each have.
- A helper limit update the host refuses is reported instead of silently dropped: queue changes are applied off the GUI thread, transports are closed on failure, and a profile's limits are saved only after the host accepts them.

## 3.6.3 — 2026-11-03

- The walltime field defaults to empty — no time limit — instead of a preset limit.

## 3.6.2 — 2026-11-03

- Job Server setup is guided, and a submission is checked against the server's total resource budget before it is sent.

## 3.6.1 — 2026-11-02

- Host Monitor: the CPU and memory gauges and history graphs keep a consistent height, cards can grow for additional jobs, and running-job rows use uniform spacing.

## 3.6.0 — 2026-11-02

- Individual Hold and Release for waiting jobs in the built-in Bash and PowerShell helper queues. A held job stays on the host, uses no running slots or resources and cannot be started by Force; releasing it preserves its After conditions, scheduled start and priority. Manual holds and After waits display HELD with their reasons, and Details has Apply Priority, Hold and Release controls. Hold and Release are also in the local API, the Python client and the CLI. Running jobs are not suspended, and a helper already running on a host must drain its queue before manual Hold becomes available.

## 3.5.2 — 2026-11-01

- Job Details displays the complete saved job record and submission preset — the Force chain, the preceding job and its completion condition, scheduled start, timestamps, file and download metadata, and Job Server identifiers when present — with current host settings labelled separately from the submission snapshot. Priority displays as its number, without the helper-queue explanation.

## 3.5.1 — 2026-11-01

- Host Monitor cards show every running job directly, one line per job. Job rows stay stable during polling, update as jobs finish, and keep full names and queue IDs in tooltips.

## 3.5.0 — 2026-10-31

- Built-in helper queue priorities from -1000 to 1000: higher values run first, equal values keep submission order. Priorities are set at submission and changed through the monitor, the API or the CLI.
- A forced submission can be made to wait for the previous forced job on the same host, including in batch submissions.
- Double-clicking a job that has not started yet shows useful details, and the Job Monitor has Tail File beside Tail Log.
- A helper already running on a host keeps its existing rules until its queue drains; running jobs are not interrupted.

## 3.4.2 — 2026-10-30

- The mouse wheel scrolls settings dialogs again.

## 3.4.1 — 2026-10-29

- Job Server log viewing uses the dedicated log endpoint: the API log command and the file-tail view no longer reject job.log as an unsafe or reserved result path. Ordinary result paths keep their existing validation.

## 3.4.0 — 2026-10-29

- The standalone Job Manager serves the local API. Only MoleditPy started it at launch, so a standalone window — now the whole point of the PyPI package — came up with the API off whatever the setting said, and `moleditpy-job` and every agent pointed at it found nothing to talk to. Both standalone forms resume it as the plugin does; the tray process retries for up to a minute while a MoleditPy that handed over still holds it, and the client's messages no longer assume MoleditPy is the one running.
- Job database writers wait up to 30 s for another writer's lock instead of giving up after SQLite's 2 s: each writer holds the lock across a few full fsyncs, so a save from one window could lose to another's and drop a job update. Readers wait 10 s.
- A forced Windows job is no longer reaped while its pid file is being swapped: the reap pass could find neither pid nor exit code, judge the job over and move it to done/, so the job never started. With neither a status nor a live pid the reaper now looks again after half a second; a job that wrote its exit code is still reaped at once.
- The GitHub Release carries PyPI's signed attestations beside the wheel and sdist, and a publish that wrote none fails rather than releasing without them.

## 3.3.4 — 2026-10-29

- A Job Manager website was added, with refreshed application screenshots.

## 3.3.3 — 2026-10-28

- A leftover instance registration from a MoleditPy that crashed or was killed no longer stalls the next start: the liveness check asks the OS whether the registered PID still exists before probing its socket, so a dead entry is cleared in milliseconds instead of costing up to two seconds each on Windows.

## 3.3.2 — 2026-10-26

- File text viewers have Open in MoleditPy: the original source file is handed to the editor, and an accepted hand-off closes the viewer and its File Browser, while a cancelled or refused open leaves both windows available with inline feedback.
- Job Server operations reuse bounded, expiring authentication state in memory across polls, reducing authentication writes to the server. Server identity, credentials, TLS trust, expiry and revocation checks are still enforced, token caches are not persisted, and mutations are not automatically replayed.

## 3.3.1 — 2026-10-26

- The instance heartbeat that rewrote a file every two seconds while idle is removed: instances write one registration at startup and prove liveness through a loopback socket with a per-start random token, and a normal shutdown removes the registration. Quit every Job Manager monitor and tray process from 3.3.0 or earlier before upgrading — they do not speak the new protocol.

## 3.3.0 — 2026-10-26

- SQLite job databases: new job lists use `.pmejdb`. Existing `.pmejbs` and `jobs.json` lists remain JSON until converted with File > Convert to Job Database...; opening or reloading a list never converts or saves it. Save As offers both formats, and both extensions are accepted by File Import and drag-and-drop.
- Saving is transactional with per-window baselines, so one window's save preserves other local windows' additions, updates and removals, and a name or timestamp edit cannot rewind another window's scheduler state.
- Shared files do not embed host credentials or result file contents. Do not use a synchronisation folder as a multi-host live database service.

## 3.2.0 — 2026-10-25

- SCP downloads and scheduled starts were fixed, and the supported scheduler versions were verified against real schedulers and documented in the README.

## 3.1.6 — 2026-10-25

- Fixes from a detailed audit of the whole source.

## 3.1.5 — 2026-10-24

- Fixes from a full-source audit.

## 3.1.4 — 2026-10-23

- The download lifecycle and file browsing were fixed.

## 3.1.3 — 2026-10-22

- The job table has a No. column, numbered in submission order with the oldest job as 1; the default sorting is No., newest first, and filtering keeps each job's number. Job lists are saved in schema v2 with the number stored per job; existing files remain readable and convert on save.
- Case-insensitive text sorting and numeric Queue ID ordering were fixed.

## 3.1.2 — 2026-10-22

- The File Browser opens modelessly, so the job monitor remains usable. Double-click and Open in Text Viewer leave the browser open while showing a modeless text viewer, including after downloading a remote file; Open in MoleditPy closes the browser. Closing the browser safely disconnects pending download handlers.

## 3.1.1 — 2026-10-22

- The SSH host dialog remembers the last confirmed host and preselects it next time, including after a restart; cancelling preserves the previous choice, and removed or unavailable hosts fall back to the first available SSH host. The toolbar order is now SSH Terminal, then Host Monitor, and the File Browser buttons are back on a single row.

## 3.1.0 — 2026-10-22

- File Browser: clearer English naming, text preview on double-click for non-binary files, and an explicit Open in MoleditPy button. BOM-marked UTF-16 and UTF-32 logs display correctly.
- SSH Terminal, beside Host Monitor, opens a chosen SSH host's home directory in the native system terminal, and a job's context menu offers SSH Terminal Here for its remote directory. Native terminals and OpenSSH give a real PTY — full-screen TUIs, resizing, Ctrl+C and authentication prompts — with ports, keys, jump hosts, custom options and ssh_config aliases supported. Saved plugin passwords are not passed to the SSH process.

## 3.0.4 — 2026-10-21

- On shutdown, workers are drained and queued API calls are cancelled safely.

## 3.0.3 — 2026-10-21

- A new shell-script job defaults to Bash, and web job states are coloured.

## 3.0.2 — 2026-10-21

- Fixed Qt worker sender lifetimes, which could break background work.

## 3.0.1 — 2026-10-20

- Fixed lost callbacks and a crash in ownerless run_async, which could drop background results.

## 3.0.0 — 2026-10-19

- Migrated to PySide6 for MoleditPy 5.


## 2.6.3 — 2026-10-14

- WSL submissions wait for background children to leave the submitting WSL session before returning, so queued and direct jobs actually start and create their logs instead of dying with the session.

## 2.6.2 — 2026-10-14

- WSL commands run with `wsl.exe --exec`. Before, the rest of the line went to the distribution's default shell, which expanded every $var first, so every WSL submission to the helper queue failed while taking a queue number — after the job directory and input had already been created. Refresh Now's cooldown is 1 s instead of 10 s, enough to stop a double click or a held F5 from launching overlapping polls.

## 2.6.1 — 2026-10-14

- Jobs can be submitted to WSL from an input file opened as a \\wsl.localhost path: a path into the distribution the job runs in is used by its Linux path directly, instead of failing because wslpath rejects that prefix. A file WSL still cannot name \u2014 a network share, another distribution's files \u2014 is no longer an error either: the upload streams it in as base64 on stdin, and the download reads it back from stdout between markers so login-file output cannot leak into the result.

## 2.6.0 — 2026-10-13

- Optional Job Server backend: a Job Server can be added as a host, and jobs are submitted to it and monitored like jobs on an SSH host.

## 2.5.3 — 2026-10-11

- Fixed duplicate tray icons appearing after a plugin reload.

## 2.5.2 — 2026-10-09

- Internal refactoring, and the file-path controls in the dialogs were improved.

## 2.5.1 — 2026-10-09

- Hardening across downloads, the local servers, secret handling, UI text and the release process.

## 2.5.0 — 2026-10-08

- The Job Manager and the Host Monitor share menus and actions, and reloading a job list is safer.

## 2.4.1 — 2026-10-07

- Text viewer: a viewer opened from a modal chooser (Open Results, Tail Specific File) raises itself once the chooser has finished closing, instead of landing behind the monitor.
- Text viewer: a "Follow end" toggle decides whether a reload keeps your place — scrolling up turns it off and reloads keep the scroll position and selection, scrolling back to the end turns it on. A result file opens at the top; a tail at the end. The window gains a menu bar (File, Edit, View), the find bar shows the match count ("3 of 12"), and Esc closes the find bar before the window.

## 2.4.0 — 2026-10-07

- Host status, host files, force-run and a LOST re-check reach the API and the GUI. GET /hosts/{id}/status returns cores, load and memory from one probe and, on a helper-queue host, what is running, what is waiting in dispatch order and how many jobs are ahead of each. force_run on submit, and POST /jobs/{id}/force for a queued job, start it now past the job limit, the budgets and the FIFO order (a Force run box in the wizard, Force Run Now in the job menu). Files outside a job directory can be listed, measured (size and sha256) and downloaded through the API, and POST /jobs/{id}/recheck re-reads a finished job shown as LOST; routine polling on a helper queue falls back to the helper's record before calling a job LOST.
- Text results open in the plugin's own read-only viewer, with a find bar, instead of being handed to MoleditPy's loaders: opening a .txt result froze MoleditPy when another plugin claimed the extension. The result chooser gains Open in Text Viewer, which shows any file as text; a file over 5 MB shows its last 5 MB, where an output says how it finished.
- Submitting on Windows no longer waits for the job: the built-in scheduler and the helper are started without output redirection, which had made the child inherit the pipe the submit command's output is read through, so a submission returned only when the job ended — or, for the helper, once the whole queue had drained.

## 2.3.4 — 2026-10-07

- The job table has a Submitted column and sorts by it by default, newest first. The table only showed when a job was last updated, so the order shuffled every time a poll touched a job; submission time never changes, so the order stays put.

## 2.3.3 — 2026-10-06

- A taken-over Job Manager keeps running after MoleditPy closes.

## 2.3.2 — 2026-10-02

- Fixed the host stats probe on machines with large CPU counters.

## 2.3.1 — 2026-10-02

- Fixed Open MoleditPy and menu dead ends.

## 2.3.0 — 2026-10-02

- The web monitor can be served without the Host Monitor window open.

## 2.2.1 — 2026-10-02

- The manager closes with MoleditPy when the Job Manager was never opened.

## 2.2.0 — 2026-10-02

- Only one standalone Job Manager runs at a time.

## 2.1.0 — 2026-10-02

- One Settings window instead of several; the app-icon badge was fixed and the original icon restored.

## 2.0.0 — 2026-10-02

- Tray menu and Windows taskbar presence, with hand-off to a tray process, so the manager can keep running from the tray.

## 1.8.2 — 2026-09-29

- Reloading the plugin closes the previous load's local API. The host reloads a plugin by re-executing the module and calls no teardown hook, so the old load's API server kept its port and api.json; each load now leaves its stop function in the host's per-plugin registry and the next load calls it first.

## 1.8.1 — 2026-09-29

- A second instance no longer starts its own local API when another instance already serves it. Instances share one state directory and one api.json, and the second used to overwrite the endpoint file with a listener on a random port; it now detects the live endpoint and defers to it, a stale file left by a crash is ignored, and the API dialog reports the deferral.

## 1.8.0 — 2026-09-29

- Per-host monitor and poll overrides, more submit options, and scheduler fixes.
- Submit options fill placeholders per word, and are ignored on hosts without a queue.
- A shared mirror opens on the machine last submitted to.
- The runner frees a slot when the job writes its exit code, not when its process dies, so the next job starts as soon as the result is known.

## 1.7.2 — 2026-09-27

- Web monitor: an Auto theme follows the system. The theme button cycles Auto → Light → Dark; Auto is the default, follows an OS switch made while the tab is open, and checks again when a hidden tab comes back into view. A light or dark choice saved by the old two-state page is still honoured.

## 1.7.1 — 2026-09-23

- Maintenance release: the plugin's tags and description are aligned with the plugin registry entry, which is re-synced from them on every release. No functional changes.

## 1.7.0 — 2026-09-23

- Review fixes for the 1.7.0 release.

## 1.6.7 — 2026-09-14

- A host's login commands are joined with real newlines instead of "; ". Squashed onto one line, a comment in the user's own setup — such as "# OpenMPI (for ORCA)" above the export that needs it — commented out everything after it: the exports and the payload command itself, so the host looked silently unreachable rather than misconfigured.

## 1.6.6 — 2026-09-12

- Security: a helper-queue entry name read back from a job list is refused unless it matches the shape the plugin itself writes. The name is interpolated into shell commands on the host, so opening a crafted job list and pressing Cancel could run a payload on that host under the user's own account. Cancelling a job that never reached the queue also returns early, as releasing one already did.
- Security: an input file name a shell would read as syntax (such as `mol$(id).inp`) is refused — the wizard warns, the API answers 400, and the runner raises before the job directory is made, so a refused name leaves nothing behind on the host. {input} and {stem} are substituted onto the command line unquoted, and an input file is not always one the user named: it arrives by email, from a shared directory, or from an API caller.
- Security: fetched and relayed files no longer pass through a shared, predictable temp directory. On a multi-user machine another user could create /tmp/moleditpy_job_manager_cache or the relay directory first as a symlink and choose where the write landed, and read what arrived. Both now live under ~/.moleditpy/job_manager, created 0700, and the job id is sanitised before it becomes part of a path.
- Security: the local API client refuses to send its bearer token to a non-loopback URL taken from api.json. The server only ever writes a loopback URL, so anything else means the file is not the one the server wrote; the refusal says to delete the file.
- Security: an exported CSV cell beginning with =, +, - or @ is written as text, not as a formula. An export carries job names, commands and error text and exists to be sent to somebody, so the person who opens it is not the person who chose what is in it.
- The Hosts dialog shows a new host key's type and SHA256 fingerprint before asking whether to trust it, and files it only on yes. The fingerprint is now the string ssh and ssh-keygen print; before, the key was fetched only after the user agreed, and the fingerprint shown was a truncated MD5 that matches nothing a user can obtain elsewhere.

## 1.6.5 — 2026-09-09

- The web monitor icon's blue now matches MoleditPy Blue (#3577f7), the main application's brand colour, exactly; the PNG fallbacks and the README icon are regenerated from the SVG.

## 1.6.4 — 2026-09-09

- Maintenance release: the README gains the Zenodo concept DOI badge, placed first, and the icon moves under the screenshots. No functional changes.

## 1.6.3 — 2026-09-09

- Maintenance release: the README shows the plugin icon. No functional changes.

## 1.6.2 — 2026-09-09

- The web monitor's icons are served as URLs — /icon.svg, /icon.png, /apple-touch-icon.png and /favicon.ico — instead of data: URIs, because Safari renders no data: favicon at all and iOS accepts none as an apple-touch-icon, so the icon was missing on exactly the device the page is meant to be read from. The icons are served without the token (the drawing is identical in every install and already public); everything else still answers 401 without one. The page drops to 9 KiB from 16 as a side effect.
- A refused local API request drains the request body before answering, so a caller posting a large body with a wrong token reads the JSON refusal instead of a dropped connection; the same rule already applied to the 413 path and now applies to every refusal.

## 1.6.1 — 2026-09-09

- The web monitor page ships the icon as PNG and apple-touch-icon alongside the SVG, so Safari and iOS get one: Safari renders no SVG favicon, and adding the page to a phone's home screen produced a screenshot tile. The page is 16 KiB rather than 4.5, almost entirely icon, once per load and not per poll.

## 1.6.0 — 2026-09-09

- An About window, with the menu entry that reaches it, shows which version is running — the one thing a bug report needs — with a Copy button for the version line and a clickable, selectable repository URL.
- The plugin has an icon, a server rack with its lights on, drawn for 16 px and shared by the web monitor page and the plugin's own windows; a Qt build without QtSvg gets an empty icon instead of a failure to open.
- The CPU meter's instantaneous sample is scaled by threads, matching its label. The POSIX probe's reading peaked at the physical core count while the meter divided by threads, which would have capped the bar below 100% on a fully loaded hyperthreaded host for ever; the Windows probe scales by logical processors the same way, and cores are still reported for the runner queue's own budgeting.

## 1.5.4 — 2026-09-09

- Web monitor: the header controls get a row of their own. "Refresh" was written before the theme button and so appeared to name it, with the dropdown it actually labels on the far side; the toggle now comes first and the label sits against its own select. The group also no longer moves between the first row and the second as the clock text changes length — it is one unit that always takes a full-width row, and the clock truncates instead of pushing anything.

## 1.5.3 — 2026-09-09

- Web monitor: the access token persists. It was minted per server, so closing and reopening the Host Monitor invalidated every link saved on a phone and every cookie already issued; it now lives in its own file, web_monitor_token, written with the same private mode as the API's — separate from it, because that one grants full control and a read-only page is no reason to paste a full-control secret into a phone's browser history. "New link..." replaces it deliberately, after asking. The page gains a light/dark button, and the footer names the Job Manager version.

## 1.5.2 — 2026-09-09

- Web monitor: the page chooses how often it polls — 2 s to 5 min, or Paused — kept in the browser, since the cost is paid by whoever is holding the phone. Light and dark schemes both work, light the default, with bar colours picked per scheme. The footer names the version the server stamps as it answers, so a cached page cannot claim a version that is not the one replying.
- Tokens are never minted in a shape a command line cannot carry: about one token in sixty-four began with "-", which argparse read as an option name, refusing the documented CLI command with a message that named neither the token nor the workaround. Only the first character is drawn from a smaller set; the web monitor's token goes through the same helper.

## 1.5.1 — 2026-09-09

- Web monitor: the page can reach its own data, and Run no longer freezes the window. Its Content-Security-Policy blocked every poll — connect-src fell back to a default-src of 'none' — so the monitor said "reconnecting..." for ever against a server answering each request correctly. And `tailscale serve` sat waiting on a certificate the tailnet cannot issue until HTTPS is enabled there: readiness is now checked first and says which setting to change, stdin is closed, and the Tailscale commands run off the GUI thread with the buttons disabled while one is in flight. The README documents the HTTPS prerequisite and the troubleshooting table gains the web-monitor symptoms worth recognising.

## 1.5.0 — 2026-09-09

- The Host Monitor can be served read-only to a browser, for checking on a run from a phone. The socket binds 127.0.0.1 and nothing else; reaching it from elsewhere is `tailscale serve`, which the new dialog spells out. There is no route that cancels, submits or downloads. It is off the first time the window opens and remembered after that, and the GUI thread publishes a finished snapshot that the HTTP thread only reads.
- The Tailscale command runs from the dialog: Run does it and reports Tailscale's own message on failure, and Unpublish sits beside it, offered only when this dialog is what published. The tailnet address is a field with a Copy button, carrying the real DNS name read from `tailscale status`, instead of a placeholder label that could not be copied.

## 1.4.0 — 2026-09-08

- A fresh local Windows host defaults to the PowerShell scheduler. The bash scheduler is the profile default, and on Windows that means Git Bash or WSL has to already be installed, while the plugin's own PowerShell scheduler needs nothing; switching a host to "This machine (no SSH)" on Windows now nudges a still-default scheduler selection to PowerShell. A host deliberately set up with bash is left alone.
- A local host's tilde is resolved before it reaches the shell, the same way for commands and for file moves. LocalTransport ran shell commands through bash but moved files through Python, and each expanded "~/moleditpy_jobs" through its own resolver — where bash's $HOME and Python's expanduser disagreed, mkdir and upload landed in one directory while cd and chmod looked in another, and every submission failed on chmod for a script that really was on disk.

## 1.3.1 — 2026-09-02

- The host card shows all three load averages the host keeps. The single number printed before spliced the instantaneous CPU busy fraction into the 1-minute slot beside the kernel's 5- and 15-minute averages, so the first of the three was a different measurement in a different unit from the two beside it. The probe now reports them separately: `load` stays the instantaneous reading the CPU meter draws, and `loadavg` carries the 1, 5 and 15 minute averages verbatim; a host with no /proc/stat sends no instant reading, so the meter falls back to the 1-minute average. Windows keeps no run-queue average and shows none.

## 1.3.0 — 2026-09-01

- A local API lets another program submit jobs. The plugin could only be driven by a person; there was no way to submit a calculation without a hand on the mouse. The API serves on 127.0.0.1 behind a token, is off by default, and is switched on from Extensions > Job Manager > Local API..., where the port and the token live — masked until asked for, and New token invalidates every client using the old one. A request builds a SubmitPreset and calls the same submission path the wizard calls, so a job that arrives over the socket is polled, chained, downloaded and announced by the code that was already there; a submission naming neither a command nor a preset is refused, so a caller that forgot the command cannot silently run the default template. A standard-library client with a command line is included, for copying next to a program that has never heard of MoleditPy.
- docs/API.md documents the whole contract — switching it on, discovery, the client, the command line, every route and field, the error table and worked recipes — and the security model corrects its claim that no secret is ever written to disk: the API generates its own token and stores it, which is distinguished from a credential of the user's, of which there are still none.

## 1.2.0 — 2026-09-01

- A Reload List button takes in changes another instance made. Two Job Manager windows share one jobs file and each holds the whole list in memory, meeting only on save, so a job submitted, finished or removed in the other stayed invisible here for the rest of the session. Reload re-reads the file and merges it in: unknown jobs are taken, a disk record with a newer updated_at wins, and one gone from the file is dropped — except a job this session has mid-transfer, whose record the worker thread owns, and an UPLOADING record on disk, which means another instance is uploading now rather than that a process died. A missing jobs file is a reload that changes nothing, instead of being read as a list somebody cleared.
- The standalone monitor has its notifications back: launched with `python -m job_manager` it built its service directly, and the one place that connects the finished signal to the notifier is the shared service factory, so a user watching from the standalone window learnt that a six-hour job had finished only by looking at the table.
- A local host is treated as owning its own directories. Its output was listed as "On Host (Not Downloaded)" and had to be copied to a second place before it could be opened, although it was already sitting where the dialog was looking; and an input saved inside a local host's own root did not select that host in the submit wizard. WSL is deliberately excluded: its root names a path inside the distribution's filesystem, which this side cannot open by that name.
- The host probe reads memory where a host has no MemAvailable — Git Bash's /proc/meminfo and older kernels publish MemFree only — instead of drawing an empty memory bar beside the total. MemAvailable is still preferred wherever it exists.
- Host Monitor teardown runs once per close rather than three times, the hosts dialog no longer asks twice about unsaved changes when Discard is chosen, and a monitor built and closed without ever being shown no longer keeps asking every host over SSH for the rest of the session.

## 1.1.3 — 2026-08-23

- A real failure is no longer reported as LOST when the payload changes directory. The wrapper's EXIT trap wrote its sentinel to a name relative to the job directory; a command template like `cd elsewhere; run_it` left the trap running in that other directory, so the sentinel was written there, the poller found nothing in the job's own directory, and a real exit code was reported as LOST. The sentinel path is now absolute, built from the job directory at script-build time, in both the bash and PowerShell wrappers.

## 1.1.2 — 2026-08-20

- The submit wizard fits its window, and greyed controls say why they are greyed. The wizard demanded about 890 px against a 760 px window, so everything below the widest row sat behind a horizontal scrollbar; it now takes 622 px. Qt shows no tooltip for a disabled widget, so the reason sits on the control itself, or on the line beneath the two chain ticks, whose own text is too long to carry it.

## 1.1.1 — 2026-08-19

- The host card's history bars are two-thirds of their previous height: the taller bars read as a wall of colour, and cost a third host its place in a window that could otherwise show all three at once.

## 1.1.0 — 2026-08-19

- A finished job can be posted to a chat room as well as to this desktop. A webhook URL in the new Chat alerts... dialog sends the same sentence to Slack, Discord, Teams or anything else that takes a JSON POST, which is what puts it on a phone; the payload key is decided by the URL, since the services disagree, and the dialog sends a test message so a wrong URL is discovered there rather than hours later by nothing arriving. Chat messages get their own tick beside the desktop one: saving a URL does not switch it on, and clearing the URL switches it off.
- Every submission is asked about promptly, not only the first of a burst. The early query after a submission was scheduled once if none was pending, so a second job handed over seconds later was "covered" by a timer that fired before the queue had any status for it, and its real first status was a whole poll interval away. The kickoff now extends past the most recent submission and runs again until nothing new has arrived.
- Host cards no longer squash their bars when the window is a row too short for the hosts in it: a card refuses to be shorter than the height it asked for, and the bars take the height the card has spare.

## 1.0.2 — 2026-08-19

- Opening a result clears the editor first, with the unsaved-changes check, for every route. The built-in loaders for .xyz and .mol cleared the whole document themselves with the check skipped, so an automatic open after a download threw work away with no prompt; a result claimed by an analyzer plugin cleared nothing, leaving the molecule from before the job on the 2D canvas beside a 3D view of what came back — two different structures shown as one document.
- A plugin handoff ("Submit to Cluster") prefers an enabled host that has an equal path configured, most recently submitted to first, instead of falling back to whichever host was submitted to last and sending work to an unmirrored machine whose results then had to be downloaded file by file.
- The host card counts a job that failed as finished, and a job being fetched as active. It read "14/21 done" with six failed or cancelled jobs indistinguishable from six still to come, and went quiet for the whole of a transfer because DOWNLOADING was in neither of its hand-listed state sets.

## 1.0.1 — 2026-08-19

- The equal-path (mirror) host is detected however the input file arrived — "Add files..." or a drop onto the open wizard included — not only through the generator handoff, Resubmit or a drop on the monitor, so for most users the feature now runs at all. Detection never overrides a host the user picked deliberately.
- A job asking for more than the machine has is refused where the capacity is really known — a helper-queue host with the budget typed in — rather than clamped by the queue and run alone at the smaller size. A cluster enforces its own limits, and a host on "detect" learns its numbers only on the machine itself; neither is refused.
- Wizard fixes: unticking "Reuse another job's file" no longer leaves "Submit each file as its own job" greyed for the rest of the wizard; a greyed control names its own reason in its caption; and Tail Specific File offers the calculation's own output first instead of the wrapper's job.log.

## 1.0.0 — 2026-08-19

- Version 1.0.0: the feature set the plugin was written for is complete — submit over OpenSSH, paramiko, WSL or no network at all; SLURM, PBS, SGE, a bash runner queue and a PowerShell one; chaining, scheduled starts, file relay, batch drop, the live host panel and the round trip back into MoleditPy. Nothing in this release but the number.

## 0.20.0 — 2026-08-19

- A relayed job's results land beside its own input again. Submitting with "reuse a file from a previous job" writes a substituted copy of the input to a scratch directory, and that copy was recorded as the job's input — so every relayed job downloaded into the temp relay folder instead of next to the file the user chose, and Resubmit pointed at a scratch path. The upload list is now separate from the job's own input list.
- Two inputs with the same name from different folders no longer become one: the scratch directory was keyed on the clock and the pid, so two files materialised in the same second shared it, and the second overwrote the first. There is one directory per call now.
- A [prevfile] tag with the relay box unticked is refused up front instead of being shipped verbatim, which left the program reading a file literally named "[prevfile:.xyz]" and failing an hour later, when the calculation did.
- A SLURM scheduled start is no longer out by the timezone difference: --begin was given a bare wall-clock stamp, which the controller reads in the cluster's own local time, so "start at 9pm" chosen in Tokyo started the job at 9pm UTC. It is a delay now, evaluated by the controller at submission. PBS and SGE have no relative form; the limitation is documented.
- The Open Result window disconnects from the service when it closes, and a refused download — one already running for the job — no longer leaves it reading "Downloading..." with its button disabled for the rest of the session.

## 0.19.1 — 2026-08-18

- A remote Windows host is pointed at its own home, not this machine's. The PowerShell dialect expanded a leading ~ with the local machine's home before quoting, on the grounds that PowerShell does not expand a tilde inside a quoted string; it does, so the host's job directory was created, listed, polled and tailed under C:\Users\<whoever is sitting here> on the far end, and the helper queue and the plugin's own housekeeping were pointed at two different directories on the same host.
- Smaller fixes: the reason a helper-queued job never ran reaches the job list instead of dying on the poll thread's private copy of the job; a re-read sentinel's exit code is applied even to a job already in its final state; the paramiko backend honours an ssh_config Port (the profile's default port had silently overridden it); closing an OpenSSH transport no longer leaves a temp directory per poll behind an unreachable host; and a relay file name containing a quote can no longer break out of the quoting of the error message built around it.

## 0.19.0 — 2026-08-18

- Another job's file can be reused through a [prevfile:.ext] tag, or [prevfile:.res/.xyz] for a nested result: the tag is replaced with a filename resolved from the other job's own naming convention, and the copy is written into the generated wrapper script, to run after whatever already gates the job's start — which is what lets a job that has not finished yet be the source. The submit dialog chains the new job behind the source (afterok) so the copy never runs before the file exists. The runner helper script is identified by plugin version instead of a content digest, and a stale script on a host is left in place rather than deleted.
- Dropping several files onto the wizard or the monitor submits each as its own job by default — the far more common reason to drop a pile of files — rather than combining them into one job's input list; hold Shift while dropping for the old behaviour. The wizard's "Submit each file as its own job" checkbox is the same switch by hand, and chaining is turned off the moment batch mode is switched on.
- The job table sorts by clicking a header and filters by typing, through a proxy model; sorting reads the raw value rather than the formatted column text, so "10m" does not sort before "2m", and filtering matches any column.

## 0.18.0 — 2026-08-18

- WSL is a backend: everything stays on the Linux side and wslpath translates the files that cross. A Windows path is quoted inside the command, never passed as its own argument, since wsl.exe eats the backslashes of an unquoted argument.
- A Windows host can be driven over SSH: commands are sent as base64 `powershell -EncodedCommand`, so they survive whatever the server's default SSH shell is rather than needing it to be PowerShell.
- Rebuild from Folder writes one job record per directory of results, beside them and flagged reconstructed in the file itself. Such a list is read only — there is no host behind any of it — and the flag survives the file being closed, moved or reopened.
- Cancelling one job of a chain releases the jobs behind it instead of stranding them: the helper queue blocks a dependent whose predecessor did not exit 0, and a cancelled job leaves no exit code at all, so cancelling the middle job used to throw away the rest of the chain. On a host with the helper queue, chaining is off by default, since that queue already schedules on cores and memory.
- The monitor's dialogs are reworked: the three file trees — download, tail, open result — are built from one set of pieces and the download chooser gains the filter box the other two had; the host card names whatever is running, else what was submitted last, else what finished last, in two one-line labels; the history graph draws and labels its 100% ceiling; the literal text "&nbsp;" no longer appears where a host's load average belongs; and emoji are gone from every window, with every tooltip cut to one line.
- Smaller: the submit wizard opens on the host used last, or on the host whose equal-path mirror the input was written into, and uses the shared theme; a job is polled six seconds after it is submitted rather than a whole interval later; the tail window's auto-refresh interval is remembered; and a double click opens the log while a job runs and the result once it has finished. Repeated paths are faster: bash -c instead of bash -lc where the host reads its login files itself, chain analysis computed once per change, and settings.json no longer rewritten on every keystroke.

## 0.17.5 — 2026-08-16

- The file trees no longer insert the same folder twice.

## 0.17.4 — 2026-08-16

- The file tree builder is unified across the dialogs, and Open Result shows a folder tree scoped to the job directory, keeping the live filter.

## 0.17.3 — 2026-08-16

- Maintenance release: a Ruff cleanup across the codebase. No functional changes.

## 0.17.2 — 2026-08-16

- Cross-platform equal-path resolution is fixed: a POSIX-style absolute mirror root is preserved on Windows, and only relative local roots are resolved.
- Downloads, scheduling and persistence are hardened, remote file names and persisted job file names are constrained to safe shapes, and the duplicate root launchers are removed — `python -m job_manager` is the entry point.

## 0.17.1 — 2026-08-16

- The Host Monitor applies its light/dark theme during construction, so the standalone window no longer has its custom theme overwritten by the CLI launcher or applied only after it shows.

## 0.17.0 — 2026-08-16

- Standalone mode: the Job Manager runs without MoleditPy through `python -m job_manager`, with launch_job_manager.bat and a Host Monitor launcher (launch_host_monitor.bat, or --host-monitor).
- The elapsed timer is two-phase: the column shows the queue wait ("wait ...") while a job is pending and counts the run time once it starts, with both in the tooltip.
- The tail picker is a tree with a search filter, and tail auto-refresh is on by default at a transport-based cadence (5 s paramiko, 10 s OpenSSH). The Host Monitor's cards show two lines — the active job's name and overall task progress — and the monitor's settings are saved on close across all exit patterns.
- Fixes: a job's fetch patterns survive JobStore.user_templates(); CSV export tolerates a job with no command or error text; and a template suggestion is no longer offered for an ambiguous input extension such as .inp.

## 0.16.3 — 2026-08-15

- The Hosts Monitor is renamed the Host Monitor.

## 0.16.2 — 2026-08-15

- Host Monitor and Submit dialog updates, with UI scale and spacing adjustments.

## 0.16.1 — 2026-08-15

- Closing the Host Monitor no longer waits on the network. It closed every live transport synchronously on the GUI thread, and a host that had gone quiet could leave that send blocked on a stalled connection, which read as the whole window hanging on Close. The transport is now removed from the live set at once and torn down on the thread pool; the failed-probe path does the same.

## 0.16.0 — 2026-08-15

- Hosts can be enabled and disabled per profile: a disabled host is skipped by the poller, the wizard and the Host Monitor, and shown grey in the Hosts list.
- A per-host "equal path" local mirror setting: a host whose filesystem is reachable from here under the same path can open a matching local file with no download at all.
- A Manage templates... editor for the per-extension default commands and named templates, which could previously only be added, never edited, and only removed one at a time.
- The Host Monitor stands on its own: its Extensions > Job Manager > Host Monitor entry no longer opens the job monitor behind it, and its dark toggle no longer changes button size or half-applies. The job table's State column keeps its colour while a row is selected, and Open Result lists files under the host's own folder structure, greys out what is not downloaded yet, and offers to download and open a file still on the host instead of doing nothing when Open is clicked.

## 0.15.0 — 2026-08-15

- The Host Monitor is redesigned: a clean dark mode with a blue accent theme and native spin and checkbox controls, a two-column layout, per-card job status with a task progress counter, and a bottom summary bar showing count and progress without duplicate job names.
- Host load is a real-time instantaneous CPU reading from /proc/stat, for immediate responsiveness, and "load" is renamed CPU in the meter, the sparkline and the host cards; the sparkline loses its grey background fill.
- The Job Manager and Host Monitor windows are independent of the main application window, and an output file selector opens remote results through an on-demand temporary cache, with Open disabled for files still on the host.

## 0.14.0 — 2026-08-15

- Hosts at Work: a card per host beside Refresh Now, with its load average, its memory and a graph of each. It asks each host one command every two seconds and only while that window is open, holding one connection per host rather than rebuilding it every sample, so a monitor left up overnight costs a login node nothing.
- The Elapsed column ticks every second for active rows instead of advancing in poll-sized jumps: it is computed from the clock when the cell is drawn, and a cell is drawn only when the model says it changed.
- Downloading asks first: the chooser lists what is actually in the job directory as a tree, ticks whatever the fetch patterns matched, says "nothing matched" when they matched nothing, and lets you choose where it lands. Fetch patterns follow the program whose template is chosen — ORCA's .gbw and .hess, Gaussian's .chk and .fchk, VASP's OUTCAR and CONTCAR — and may name a sub-directory, matched segment by segment. job.log is never fetched automatically.
- The plugin's windows are windows: Monitor, Hosts, Submit, Hosts at Work and the log and details views each get their own task bar entry, minimise and maximise, and minimising MoleditPy no longer takes them with it. A right click on a job offers every action the buttons do, on the same conditions.
- Unsaved host edits are not lost in silence: switching host, Close, Esc or the window button asks to save, discard or come back, and coming back puts the selection where the edits are without reloading over them.

## 0.13.1 — 2026-08-15

- job.log is not a result, and is no longer downloaded as one. It holds whatever the command wrote to stdout and stderr, and it was forced into every download — and fetched besides by the `*.log` pattern that is there for Gaussian's output — so every results directory carried a job.log next to the .out. It stays on the host now, where Tail Log reads it live; naming it exactly in the fetch patterns still fetches it.
- Closing a details window no longer risks a crash reported as the plugin's fault: its Close button fired the cleanup twice, and the second pass raised a ValueError out of the Qt slot. The cleanup is connected once and no longer cares how many times it is told.

## 0.13.0 — 2026-08-15

- Job Monitor and Submit Job move to Extensions > Job Manager, through the host's menu API rather than the Plugin menu.
- The log opens in a window of its own, resizable and refreshable, and a double click on a row opens it; the four-line strip at the bottom of the monitor was shared with every status message, so the part of a long log worth reading had already scrolled past.
- A Details button shows everything recorded about a job — host, scheduler, queue id, timings, directories, exit code, the resources it asked for and the script that ran, in full. Four things are editable there: the name, the fetch patterns, the results folder and whether results download by themselves.
- The wizard remembers the last submission per host — queue, account, walltime, nodes, tasks, modules, pre-commands, extra directives, command and fetch patterns. Cores and memory are deliberately not kept while the input is being read for them: they describe the molecule, not the site. A named preset still wins over both.
- A prefilled wizard reads the input for cores and memory on every route in: a drop, the input generators' Submit to Cluster and Resubmit all went through prefill, which never scanned, so each quietly asked the queue for one core.
- Bash aliases defined in a dotfile work in launch commands: the preamble sets `shopt -s expand_aliases`, since a non-interactive shell does not expand them, so an `alias orca6=...` was read as a plain word. Every window title carries the version.

## 0.12.0 — 2026-08-15

- A host can read the login files. `ssh host command` gets a shell that is neither login nor interactive, so none of /etc/profile, ~/.bash_profile, ~/.profile or ~/.bashrc is read, while logging in by hand reads all of them — a program installed under a home directory, or provided by `module`, was therefore not on PATH for the job. A new host reads those files, guarded and each allowed to fail, both around every command sent to the host and at the top of the job script. Existing hosts stay off: reading them now could change which build of a program a running batch resolves to.
- Cores and memory are typed, not detected. Leaving them at 0 quietly meant "ask the machine", and what a shared login node reports is the whole machine rather than the share the user is entitled to. Detection is now a checkbox, off by default, and the Detect button fills the fields in without handing the budget over. A profile saved when 0 meant detect keeps detecting.
- "Save as preset" is pinned above the buttons on its own row, out of the scrolling body and away from Submit, which it sat one button away from.

## 0.11.0 — 2026-08-15

- The submit wizard shows the Command with Host, Preset and Job name, where it is visible on opening, instead of at the bottom of the Resources tab behind the queue settings; and the file list says outright that the files are optional. A job that is only a command always was accepted, but read as impossible.

## 0.10.0 — 2026-08-15

- The Hosts editor admits when it cannot save: it is disabled until a host is selected, instead of taking a profile that Save and Test Connection then silently dropped, and Save says what it wrote. Removing the last host no longer leaves that state behind unnoticed.
- A new host starts on the built-in scheduler, and the two built-in modes lead the scheduler list under that name rather than "None". The submit wizard scrolls and opens no taller than the screen, so the Submit button is reachable on a small laptop.
- Cores and memory can be entered by hand: a checkbox under the two fields turns the reading of the input file off, and is remembered. The command line was never rewritten by the scan and still is not.
- Windows' System32\bash.exe — WSL's launcher, which cannot see a Windows path — is no longer taken for a POSIX shell when looking for bash; a local host had reported a working shell and then failed every job it was given.

## 0.9.0 — 2026-08-14

- Jobs can run on work already staged on the host: an input file is no longer required, and a job can run in a directory the user prepared on the cluster, with an input file named there or with none at all. The wizard gains a "Work already on the host" box with a Check button that lists the directory before you commit to it; submitting with no input and no directory is allowed but confirmed. A provided directory is checked, not created — mkdir -p would otherwise make a typo silently and run the job in an empty directory.
- Everything the wrapper writes into a shared directory carries the job id — moleditpy_run_<id>.sh, moleditpy_<id>.log, .moleditpy_rc_<id> — so two jobs in one prepared directory no longer share a sentinel and report each other's outcome. New {name} and {jobdir} placeholders serve a command with no input file.
- A command that names {input} while the job has no input file is refused in the wizard, saying which fix to apply, instead of substituting to `orca  > .out` and failing on the host.

## 0.8.1 — 2026-08-14

- The runner that was actually uploaded is the one started. Making the runner script content-addressed meant it was uploaded under a digest name, while submit still started the old fixed name, which did not exist on a real host: "started" came back, the lock was taken, and every job sat at PENDING for ever, with the only trace in a log nobody reads. The name is now passed, the default is removed so a caller cannot fall back to a name that may not exist, and submission checks the script is there before taking the lock, answering "missing" as a submission failure rather than a job that quietly never starts. An end-to-end test now drives the whole path with a real shell and no fakes.
- The documentation states what the code already did, because two questions had no answer in it: nothing on a host is ever deleted — cancelling, removing, pruning and clearing touch only the plugin's own records, and the only directory removed anywhere is lock/ — and a resubmit is a new job with a new id in its own directory, leaving the previous run byte for byte identical.

## 0.8.0 — 2026-08-13

- The helper queue schedules on cores and memory, not just job count. Two jobs asking for 90 GB must not both start on a 120 GB machine because the cores happened to be free: overcommitting memory gets a calculation killed hours in. Both budgets default to the machine's own capacity, and cores means physical cores, not threads — nproc and ProcessorCount report logical processors, so a six-core machine claimed twelve. The host editor's new Detect button reports what it found, naming the thread count separately.
- The request is read out of the input. ORCA, Gaussian, Psi4, NWChem, Q-Chem and GAMESS all state their own memory and cores; the wizard fills the fields in rather than asking the user to keep two copies of one fact in step. ORCA's %maxcore is per core and is multiplied out. A value already typed is never written over, and the request is recorded as commented directives at the head of the generated script. The helper queue is now the default for a host with no scheduler. Found while sweeping this work: a bare Gaussian %mem is plain words, not megawords, so %mem=1000000 was read as 8 TB instead of 7 MB.
- The helper queue runs in parallel on a default host profile: max_concurrent of 0 means "no limit" everywhere else in the plugin, but the helper needs a number, so `host.max_concurrent or 1` sent it one — a strictly serial queue from a control labelled "no limit". The core budget schedules instead.
- A finished job is announced in the default configuration, and every job a failure strands is marked. The auto-download moved the job out of its terminal state before the outcome was read, so with auto-download on the notification never fired and the warning that a chain is dead was lost for exactly the case it exists for; everything that depends on the outcome now happens before the download is started. chain_blocker also walks the whole chain, so in A(failed) ← B ← C both B and C are marked, and a dead chain no longer holds a concurrency slot for the rest of the session.
- Downloads are staged under .moleditpy-part and renamed, so an interrupted transfer no longer leaves truncated bytes under the result's final name — in the directory the user is working in, and on top of the previous attempt's good copy.
- Two MoleditPy windows no longer erase each other's jobs. Each write was atomic but the read-modify-write across processes was not, so the second to save wrote its view over the first's. save_jobs() now keeps any job this session never heard of; deliberate removals are remembered so that keeping unknown jobs cannot undo a deletion.
- The helper queue can be paused from the host editor, which also gains "Apply limits now" — changing "Run at most" between submissions previously did nothing until the next submission. The completion sentinel is written beside its final name and renamed, never in place: a poll landing in the write window read an empty file and reported a job that finished cleanly as LOST.

## 0.7.0 — 2026-08-13

- Native Windows: a PowerShell scheduler and a PowerShell dialect for the plugin's own commands, so a Windows machine runs jobs with nothing to install; the bash backends still work there under Git Bash or WSL. The helper queue gains a PowerShell flavour with the same queue, the same rules and the same guarantees as the bash one.
- A queue on the host, optionally: a small runner that schedules by cores as well as job count, honours dependencies, pauses, and exits the moment its queue empties, so nothing lingers on a shared login node. Once it is up, MoleditPy need not stay running.
- "Run at most N at a time" for the no-queue mode that had no scheduler at all: submissions over the limit join the shortest lane. A chain stranded by a failure the queue's afterok can never satisfy shows BLOCKED rather than a permanent and misleading PENDING, and afterany serves jobs that are only being serialised to share a machine.
- Tracking resumes at launch, with a counter in the status bar and, optionally, on the application icon; the badge is off by default, since the icon is MoleditPy's, not this plugin's.
- An input file can be dropped on the monitor to start a job, and results land beside the input by default, with the shared download folder as the fallback; a downloaded file is never written over one of the job's own inputs.
- On Windows, a command template's redirected output is plain text: PowerShell's `>` writes UTF-16, which wrote an output file no quantum-chemistry parser could read, this plugin's own analyzers included. A corrupt job list whose chain links form a cycle no longer freezes the application, and dismissing the monitor with Esc releases the service instead of leaving every one of its connections live.

## 0.6.0 — 2026-08-07

- The generated run script works on the real queue schedulers. It began with `cd "$(dirname "$0")"`, but sbatch and qsub run a copy of the script from their own spool directory, so $0 pointed there and not at the directory holding the uploaded input: the payload could not find its input, and the sentinel was written into a directory that is deleted with the job — every SLURM/PBS/SGE job was reported LOST. The job directory is known at submit time, so it is baked into the script instead. A chained or scheduled queue job also no longer gets the no-queue wrapper's waits on top of the queue's own dependency and begin directives, which had the job sleeping until an unrelated process on the compute node exited or the walltime ran out.
- A job is never persisted in a state only a worker thread can leave. The store was saved after listeners reacted, and a finished job's auto-download moved it to DOWNLOADING — neither active nor terminal — so a job left in one was invisible for good: the poller never looked at it again and prune never aged it out. The store is now saved before anything is announced, and UPLOADING and DOWNLOADING are settled on load.
- Switching the job list leaves the archive view: _use_job_list moved tracking and saving to the file just opened but left the read-only archive on screen, so the table went on showing the archived jobs with every action disabled while writes went somewhere else entirely.

## 0.5.0 — 2026-08-06

- Chaining works on every scheduler, in its own language: --dependency=afterok on SLURM, -W depend=afterok on PBS, -hold_jid on SGE, and still a wrapper that waits for the previous process where there is no queue at all. Previously only the no-queue mode offered it.
- Scheduled start: "Do not start before" hands the job over now and tells the queue to hold it until the moment picked (--begin, -a, or a sleep in the wrapper), so MoleditPy need not be running when it starts. It combines with chaining. Directives are asserted to precede the first executable line, for hand-written Extra directives too: a queue that never reads them runs the jobs in the wrong order, silently.
- Save As writes .pmejbs again. The button had been renamed without its handler, so the extension, the file filter and the tooltip were left behind and it wrote a .json file, which Load Archive would not take back.
- Checking the Script preview tab no longer drops the dependency: the submit path asked isVisible(), which is false for a widget on a tab the user has switched away from, so reviewing the script before submitting silently unchained the job.

## 0.4.0 — 2026-08-06

- This machine as a host: a local backend runs the whole workflow with no SSH — commands go to a local bash, "upload" and "download" are file copies, and the remote root is an ordinary directory. It needs a POSIX shell, which means Git Bash or WSL on Windows, and the Hosts dialog says so when it cannot find one.
- Chaining where there is no queue: a chained job's wrapper waits for its predecessor's pid, and a third queues behind the second, so a chain of any length runs in order. The waiting happens on the machine itself, so closing MoleditPy or losing the network does not stop the chain. A waiting job shows as QUEUED rather than RUNNING.
- Submitting a no-queue job no longer blocks until the job finishes: backgrounding the whole && list left a subshell holding the caller's stdout for the job's lifetime, so a two-hour calculation held an ssh connection and a worker thread for two hours and did not appear in the table until it was over. Submitting twice in quick succession no longer silently breaks the chain either: the predecessor's pid is resolved in the worker, when it runs, rather than when it was queued.

## 0.3.0 — 2026-08-06

- **Wrong results**: a job the scheduler killed — walltime, preemption, scancel, node drain — was reported DONE with exit code 0 and truncated output, because the wrapper's EXIT trap sees $? as 0 in that case. It now records 143 (FAILED) or nothing (LOST). Redo: treat any job reported DONE before 0.3.0 whose output looks truncated as suspect, and rerun it.
- Command templates for every program MoleditPy writes input for — ORCA, Gaussian, CP2K, GAMESS, MOPAC, NWChem, Psi4, PySCF, Quantum ESPRESSO, VASP, xTB — plus your own, saved in settings.json. Placeholders accept [input] as well as {input}, with a new [output], and substitution no longer breaks on commands containing shell braces.
- Job lists: Save As / Export CSV, Clear List (which writes the current list to the archive folder, never deletes), and reopening any list by button, drag-and-drop or File > Import. `.pmejbs` is the new extension; a pre-existing jobs.json is read and migrated. Whether a list is history is recorded in the file, and an archived list opens read-only with every action disabled.
- Security: the queue id is quoted before it reaches a remote shell — a job list from elsewhere carrying `12345; rm -rf ~/important` produced exactly that command line, run by the user's own account on the cluster, the moment Cancel was pressed — and remote file names are checked before they are joined onto the local download directory, so a hostile or compromised host cannot write outside it.
- Fixes from the same review pass: the monitor disconnects from the service that outlives it when it closes (a finished job's results were opened once per window the user had ever opened); every poll no longer leaks an ssh ControlMaster directory and a persistent ssh process for the rest of the session; "Ask for a password when connecting" prompts now, so a password-only host can authenticate at all; the paramiko backend reads ~/.ssh/config, so an alias or a per-host User, Port or IdentityFile applies on both backends; and Resubmit asks instead of silently using another host when the original profile was deleted.
- docs/WORKFLOW.md, docs/ARCHITECTURE.md and docs/SECURITY_MODEL.md are added, held to the code by tests. The README's licence is corrected to GPLv3, which the repo always shipped.

## 0.2.0 — 2026-08-06

- The input-generator handoff: submit_file() is a public API other plugins call. ORCA Input Generator Pro and Gaussian Input Generator Pro now offer "Submit to Cluster..." beside Save, and hide it entirely when this plugin is absent. It opens the monitor and the submit wizard prefilled, and returns False rather than raising if this plugin has not been initialised yet.
- Resubmit reopens the wizard from a finished job — same host, same input files, same resources — using a preset snapshot taken at submit time, so a resubmit still reproduces the job after the named preset has been edited or deleted. It refuses, with a message, when the original input is no longer on disk.

## 0.1.0 — 2026-08-06

- First published release.
- Submit jobs over SSH and track them in the Job Monitor: the wrapper writes its exit-code sentinel from an EXIT trap rather than a trailing echo, so the recorded outcome is there however the script ends.
- The polling interval can go as low as 5 s, for polling a personal workstation or watching a short debug job; anything under the recommended 30 s is flagged "⚠ fast" beside the interval field, with a tooltip saying what it costs a shared login node.
