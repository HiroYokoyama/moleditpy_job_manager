# Where your data lives

Persistent state is stored in `~/.moleditpy/job_manager/`, outside the plugin
folder so updates preserve it.

| File or folder | Purpose |
|---|---|
| `settings.json` | Hosts, presets, command templates and preferences; SSH passwords are not stored |
| `jobs.pmejdb` | Tracked jobs, retained across application restarts |
| `archived/jobs_<date>.pmejdb` | Job lists preserved by **Clear List** |
| `downloads/` | Fetched results |
| `api_token` / `api.json` | Local API secret and active endpoint |
| `web_monitor_token` | Persistent web-monitor access token, separate from the API secret |

New lists use SQLite for both internal storage and portable saved files.
**File → Save As...** offers `.pmejdb` and legacy JSON `.pmejbs`. Both extensions
are registered for File Import and drag-and-drop. Existing `jobs.pmejbs` or
`jobs.json` stays in its original format until **File → Convert to Job Database...**
is chosen. Conversion verifies the DB, archives the original bytes, then switches
tracking to the DB. Close other windows using the legacy list before converting.
Reading a file never converts or saves it.

Use Save As to share a consistent snapshot; no result files or host credentials
are embedded. SQLite uses rollback journaling, so a completed export is one file.
Concurrent editing is intended for local processes with working filesystem locks,
not a database opened from several computers through a sync folder.

Job lists can also be exported to CSV. Archived lists open read-only.
Result-folder imports also produce read-only lists. See
[job-list management](WORKFLOW.md#7-keeping-exporting-and-clearing-the-list)
and the [security model](SECURITY_MODEL.md) for storage and trust boundaries.

## The record beside each job

The job list is not the only copy of a job. When a job is queued, Job Manager
writes `.moleditpy_job.json` into its directory on the host, beside the
`.moleditpy_rc` sentinel (`.moleditpy_job_<job id>.json` in a directory you
chose, which other jobs may share). A download brings both files along, always
with the job id in their names, because results of many jobs may share a folder.
The record holds:

| Section | What |
|---|---|
| `job` | The job record as the list keeps it: name, queue id, the command it ran, preset, fetch patterns, note and note history |
| `host` | The host profile's name, backend, scheduler, machine, account, port, jump host and root. Never key paths, passwords, SSH options or login commands |
| `submitter` | The account, machine and operating system it was submitted from, and the local input files and their folders |
| `execution` | The job directory as given and as the host resolves it, the account it runs under, the machine's own name, the script, sentinel and log names |
| `history` | What happened, when and from which account and machine: submitted, every note change (including clearing it), cancelled, finished with its state and exit code, downloaded |

It is updated, never replaced: each change reads the record first and adds to
its history, so changes from two computers both stay. It is written to a
temporary name and renamed. A host that cannot be reached at that moment only
misses that update; nothing the user did is held up or failed by it.

Every download brings the record and the sentinel along, whatever the fetch
patterns say, so a results folder carries them too. Neither is counted as a
result. **Rebuild from Folder** and **Restore from Host** read them back; **Write
Job Records** writes them from an existing list.

A Job Server job carries Job Manager's record as one of its uploaded files, and
the server writes its own `.moleditpy_server_job.json` beside it with what only
the server knows: its job id, owner, the account and machine the job ran under,
its working directory and its note history.

## Shareable host profiles (`.pmejhst`)

Use **Hosts... → Export...** and **Import...** to share a host profile (and
optionally its saved presets) as a plain UTF-8 JSON file with the `.pmejhst`
extension. Local-only paths and auth material (`key_path`, `equal_path`,
`server_id`, `server_key_path`, `server_ca_file`) are stripped on export and
ignored on import.

Any string field in the host or bundled presets may include `{{ASK}}` markers
so the importer is prompted for their own values in one dialog:

- `{{ASK}}` — prompts using the field's own label (e.g. `Username`).
- `{{ASK:Label}}` — prompts once for `Label` and substitutes the answer
  everywhere the same label appears across the host and presets (e.g.
  `"-g {{ASK:TSUBAME group}}"`).
- `{{ASK:Label|default}}` — pre-fills the prompt with `default`.

Blank fields (`""`) remain blank and never prompt. Shell variables (`$USER`,
`$HOME`) and command placeholders (`{input}`, `{stem}`) are left untouched.
See [docs/examples/isct-tsubame.pmejhst](examples/isct-tsubame.pmejhst) for a
complete example.
