# Standard workflow

The normal path, end to end, plus what to do when a job goes wrong.

## 1. Add a host, once

**Extensions → Job Manager → Job Monitor → Hosts...**

| Field | Notes |
|---|---|
| Hostname / Username / Port | Or just the alias from your `~/.ssh/config` |
| Backend | **OpenSSH** unless the host needs a password, or **This machine** for no SSH at all |
| Scheduler | SLURM, PBS/Torque, SGE/UGE, Built-in (background process), or Built-in (Windows, PowerShell) |
| Private key | Optional. Leave empty to use your agent and `ssh_config` |
| Jump host | `user@bastion` — OpenSSH backend only |
| Remote root | Where job directories are created, default `~/moleditpy_jobs` |
| Environment | Read `/etc/profile` and your `~/.bash_profile`, `~/.profile`, `~/.bashrc` first. On for a new host |
| Login commands | Run after those, e.g. `module load orca` |

> **"But it works when I ssh in myself."** `ssh host command` gets a shell that
> is neither a login shell nor an interactive one, so **none of your dotfiles is
> read** — while logging in by hand reads all of them. A program installed under
> your home directory, or provided by `module`, is therefore simply not on
> `PATH` for the job. That is what **Environment** is for, and it applies both to
> the commands sent to the host and to the top of every job script, because
> SLURM and PBS run that script later on a compute node where nothing of the
> submitting shell survives.
>
> Two things it cannot fix. Debian's stock `~/.bashrc` returns immediately for a
> non-interactive shell, so keep module loads *above* that guard or name them in
> **Login commands**. And a bare program name is still resolved by whatever is on
> `PATH`: on most Linux desktops `orca` is the GNOME **screen reader**, not the
> quantum chemistry package, and a job calling it prints "Cannot start the screen
> reader because it cannot connect to the Desktop" and exits 1. Give the full
> path — `/opt/orca6/orca` — which ORCA requires anyway for `%pal nprocs > 1`.

> **Set up a key rather than a password.** It is less work, not more:
> `ssh-keygen -t ed25519` then `ssh-copy-id user@cluster`, once, on this
> machine. After that the default OpenSSH backend connects with no prompt and
> no extra package — and most clusters expect keys anyway, with many refusing
> password logins outright. The paramiko backend exists for the hosts where
> that is not an option.

Press **Test Connection**. It round-trips `echo` + `hostname` and reports the
remote name. An unknown host key stops here and offers to show you the
fingerprint — see [SECURITY_MODEL.md](SECURITY_MODEL.md).

## 2. Write an input

Any MoleditPy input generator. ORCA Input Generator Pro and Gaussian Input
Generator Pro have a **Submit to Cluster...** button next to Save that hands the
file straight to the wizard, prefilled — no file picker, no retyping the name.

Everything else: **drop the input file onto the Job Monitor** and the wizard
opens with it already added, named after it, and with the right command
template chosen where the extension says so unambiguously. You can also drop
files straight onto the wizard, or add them with **Add files...**.

Drop **several files at once** and each opens its own wizard window, so each
can have its own command and settings. More than ten files asks first. Hold
**Shift** while dropping to get one window and one job with every file uploaded
to it, for a command that wants more than one (a checkpoint alongside an input,
a structure and a basis set file together). The likeliest input goes first,
since the first file names the job and fills `{input}`; **Move up / Move down**
changes that. Files dropped onto an open wizard, one or several, join that job.

To run the same command on many files, add them with **Add files...** and tick
"Submit each file as its own job". It turns itself off together with "Work
already on the host", which names a single file and has no answer for a batch.

Dropping onto the *main* MoleditPy window is not the same thing — input
extensions are deliberately not claimed application-wide, since that would take
`.inp` and `.xyz` away from simply being opened.

## 3. Submit

**New Job...** collects four things:

1. **Host and preset.** A preset is a reusable resource request for one host.
2. **Input files.** The *first* one is what `{input}` expands to; the rest ride
   along into the same remote directory (basis sets, restart files, POTCAR...).
   Each row is numbered on the left, and `{1}`, `{2}`, ... in the command name
   the file in that row.
3. **Resources** — queue, walltime, nodes, tasks, CPUs, memory, modules,
   pre-commands, extra directives.
4. **The command.** Pick one from the **Template...** dropdown beside the field:

   | Program | Template |
   |---|---|
   | ORCA | `$(which orca) {input} > {stem}.out` |
   | Gaussian 16 | `g16 {input}` |
   | Gaussian 09 | `g09 {input}` |
   | CP2K | `mpirun -np {ntasks} cp2k.psmp -i {input} -o {stem}.out` |
   | GAMESS (US) | `rungms {input} 00 {ntasks} > {stem}.log` |
   | MOPAC | `mopac {input}` |
   | NWChem | `mpirun -np {ntasks} nwchem {input} > {stem}.out` |
   | Psi4 | `psi4 -i {input} -o {stem}.out -n {cpus}` |
   | PySCF | `python {input} > {stem}.out` |
   | Quantum ESPRESSO | `mpirun -np {ntasks} pw.x -in {input} > {stem}.out` |
   | VASP | `mpirun -np {ntasks} vasp_std > vasp.out` |
   | xTB | `xtb {input} --opt > {stem}.out` |
   | Bash script | `bash {input}` |

   The list puts the likely program first for the input you selected, and fills
   an empty command automatically when the extension is unambiguous. `.inp` is
   left alone — ORCA, CP2K and GAMESS all use it.

   Dropping a `.sh` script fills an empty command with `bash {input}`. A
   command you typed or saved as the extension's default takes priority.

   `srun` works in place of `mpirun -np {ntasks}` on most SLURM sites.

Check the **Script preview** tab: that is the exact script that gets uploaded.
Then **Submit**.

### What the wizard remembers

The wizard opens on the host you submitted to last, unless the job it was
opened for says otherwise -- Resubmit, an input generator's handoff, or an
input file written into a host's *equal path* mirror, which is that host's
filesystem seen from here.

A handoff from an input generator ("Submit to Cluster" in ORCA or Gaussian
Input Generator Pro) has no host in mind at all: the file was saved wherever
you pointed the save dialog. Those open on a host that has an *equal path*
configured where you have one, since that is the machine whose results need no
downloading — the one you submitted to most recently among them, and the last host
used when that host is itself mirrored. Pick a host yourself and it stays
picked; add a file that really does live in a mirror and that host wins, as it
always does.

A host that *is* this machine counts as mirrored without being told so. Its
**Remote root** is already a directory here, so the equal-path box is greyed
out for it — there is nothing to fill in. An input saved anywhere inside that
root selects the local host by itself, and its results open straight from the
job directory rather than being copied somewhere else first. WSL is the one
local backend this does not apply to: its root is a path inside the
distribution's own filesystem, which Windows cannot open under that name.

What describes the *site* rather than the molecule -- queue, account, walltime,
nodes, tasks, modules, pre-commands, extra directives, the command and the fetch
patterns -- is kept in a named preset. The previous submission's fields are not
copied onto the next one. By default a new submission opens on an empty form;
**Settings → Submit** can make it open on the preset last used on that host, or
on the host's default preset (see *Defaults for a new submission* below). A
preset you pick yourself always wins.

**Cores and memory** describe the molecule. With **Take these two from the
input file** ticked they are read from the input each time, so last week's
twelve cores are not carried onto a job that does not need them.

### Where the results go

Beside the input file, by default — the directory you are already working in.
Untick **...next to the input file** and they go to one shared download folder
instead; a job with no local input to sit beside uses that folder either way,
as does one whose input directory has since gone.

An input file is never overwritten by a downloaded result of the same name, so
a fetch pattern of `*.xyz` against an input called `mol.xyz` leaves your file
alone. When the job wrote its own version of that file, as an ORCA optimisation
started from `mol.xyz` does, it is saved beside it as `mol.result.xyz`.

**The wrapper's own `job.log` is not downloaded.** It holds whatever the command
wrote to stdout and stderr, while the calculation's real output is the file the
command was told to write — and `*.log` in the default patterns is there for
Gaussian's output, which is a different file. It stays on the host, where **Tail
Log** reads it live. Name it exactly in the fetch patterns and it comes back
like anything else.

This also holds for a job that failed: its log, often the only place with the
stderr, stays in the job's directory on the host. Read it with **Log**, or name
it exactly to keep a copy here. An input named `job.*` (Gaussian writes
`job.log` for `job.gjf`) makes the wrapper use `moleditpy_wrapper.log` instead.

### Placeholders

Tags are written in braces:

| Tag | Expands to |
|---|---|
| `{input}` | the first input file's name |
| `{1}` `{2}` ... | the file in that row of the input list, in order; `{1}` is the same file as `{input}` (unless an input on the host is named under *Work already on the host*: then `{input}` is that file) |
| `{all}` | every file in the list, in order, separated by spaces |
| `{stem}` | that name without its extension |
| `{output}` | `<stem>.out` |
| `{name}` | the job name, reduced to safe characters (`opt run` → `opt_run`) |
| `{jobdir}` | the directory on the host the job runs in |
| `{ntasks}` `{nodes}` `{cpus}` | the resource fields |
| `{cpus_per_task}` | a longer spelling of `{cpus}` |
| `{memory}` `{walltime}` `{queue}` | likewise |

Unknown tags are left verbatim, and shell syntax that merely looks like a tag —
`awk '{print $1}'`, `if [ -f x ]` — is passed through untouched. Nothing is
quoted for you, so quote the tag yourself where the value may contain spaces:
`cd "{jobdir}"`.

`${1}` stays the shell's positional parameter rather than a file. A `{3}` with only two files in the list is refused at
submit, and in a batch each job has just its own file, `{1}`.

A command that names an input — `{input}`, `{stem}`, `{output}`, `{1}`,
`{all}` — is refused for a job that has none, rather than submitted as `orca  > .out` for
you to find in tomorrow's log.

Older versions also accepted `[input]`-style tags and `{basename}` (the same as
`{input}`). Both are gone; a saved command that still uses one is refused at
submit with the brace spelling to use instead.

### Reusing a finished job's file

These two placeholders above are substituted into the *command line*. A
different one, `[prevfile:.ext]`, is substituted into the *content* of the
input file itself, before it is uploaded — for a job that should read
something a previous job wrote: an ORCA `* xyzfile` block, a Gaussian
`%oldchk`, anything a program reads by way of a file path.

Write the tag where the path belongs and tick **Reuse another job's file**:

```
%oldchk=[prevfile:.chk]
```

Pick which job to read from — only jobs **on the same host** are offered,
since the file is moved with a single `cp` (or `Copy-Item`) on the host
itself, never downloaded here and re-uploaded. A job that has not finished
yet can be picked too: the new job is then chained to start only once that
one succeeds, and the copy is written into the new job's own script rather
than run ahead of submission, so it never runs before the file is actually
there. The filename is resolved from the uploaded input's own name
(`mol.inp` → `mol.chk`), copied into the new job's directory under that same
name, and checked for real on the host when the copy runs — a guess that
turns out wrong fails that job with a clear message in its log, rather than
letting it run against a file that never arrived.

`[prevfile:.res/.xyz]` reaches one directory down: the part before the slash
names a folder (itself named after the same stem), the part after names the
file inside it. Nothing here knows or cares what either extension means to
the program that reads it — that is between the input file and the program,
which is also why this needs an input file, and neither batch mode (there is
no single file to rewrite) nor "Work already on the host" (which already
names one file of its own).

Written as one tag, not two: `[prevfile:.res]/[prevfile:.xyz]` looks the
same once substituted, but each `[prevfile:...]` is resolved on its own, so
this asks for two unrelated top-level files named `<stem>.res` and
`<stem>.xyz` rather than a folder and the file inside it — and then fails,
since `<stem>.res` is a directory `cp -f` cannot copy as a file, and
`<stem>.xyz` was never at the top level to begin with.

### Work that is already on the host

Files staged on the cluster days ago — generated there, copied with `rsync`,
left over from a previous run — do not need uploading again. Tick **Work
already on the host** and give the directory:

| Field | Meaning |
|---|---|
| **Directory** | where the job runs. `~/runs/mol42` or an absolute path. It must already exist |
| **Input file there** | optional; a file in that directory, which `{input}` and `{stem}` then stand for |

**Check** asks the host what is in the directory before you commit to it, and
says so if the input file you named is not among them.

Input files stay optional throughout. With none, this is a **command-only job**:
whatever you type in **Command** is what runs, over what is there. Any files you
*do* list are uploaded into that same directory alongside it.

Two things differ from an ordinary job, both because the directory is yours
rather than the plugin's:

- **It is checked, not created.** A directory that is not there is an error at
  submit time, rather than a `mkdir -p` of the typo and a job that runs in an
  empty directory.
- **Everything the wrapper writes carries the job id** — `moleditpy_<id>.sh`,
  `moleditpy_<id>.log`, `.moleditpy_rc_<id>`. So you can submit several jobs
  into one prepared directory without them overwriting each other's exit code,
  which is the one collision that would make a finished job report the wrong
  outcome.

Results are fetched from that directory by the usual patterns, and downloaded
to the shared download folder — there is no local input for them to sit beside.
Nothing there is ever deleted or renamed — but a file you *upload* does replace
one of the same name, which is the one way a prepared directory can lose
something.

Submitting with no input files *and* no directory is allowed as well, and asks
first: the command then runs in a new empty directory, which is occasionally
what you want and much more often a file you forgot to add.

### Saving your own template

Type a command, then pick one of the two save entries in **Template...** and give
it a name:

- **Save current command for *host*...** keeps it to the host on the form. Use
  this when the program lives at a different path on each machine.
- **Save current command for every host...** offers it everywhere.

The same pair exists for the per-extension default: **Use this command for
every .inp on *host*** and **... on every host**. A host's own template or
default is used there ahead of the one for every host. Templates are not tied
to a program: any command can be saved, under any name.

The dropdown lists the host's own templates first (marked `[host]`), then the
ones for every host, then the built-ins. When you switch host, the command
follows: if it was filled in automatically, the new host's own default
replaces it. A command you typed or picked yourself is left alone.

**Manage templates...** (also in **Settings → Submit → Command Templates...**
and **Hosts → Command Templates...**) lists them all, with a **Host** filter
that shows what one host gets. Each entry can be edited, deleted, or started as
a host's own with **Copy to host...**. Removing a host removes its own
templates and defaults with it; the ones for every host stay.

Everything is stored in `settings.json` next to your hosts and presets.

### Defaults for a new submission

**Settings → Submit** holds what each new submission starts with:

- **New submission starts from** -- an empty form (the default), the preset
  last used on that host, or the host's default preset. Mark a preset as the
  host's default with the **☆ Default** button beside the preset list. Resubmit and an
  input generator's handoff always start from their own settings.
- The starting state of the wizard's boxes: automatic download, **Download
  every output file**, taking cores and memory from the input, opening the
  results in MoleditPy, and the warning before submitting an input again.

Ticking or unticking a box in the submit wizard changes it for that job only;
the next submission starts from Settings again.

**Download every output file** fetches everything the job directory holds,
subfolders included, instead of just the fetch patterns. It is off by default
because scratch files and checkpoints can be large. A download you start
yourself with picked files still fetches only those.

### Running on this machine

Pick **This machine (no SSH)** as the backend and the same workflow runs
locally: no hostname, no keys, no network. *Remote root* becomes an ordinary
directory here, and "upload" and "download" are file copies.

The bash schedulers need a POSIX shell — free on macOS and Linux, and on
Windows meaning Git Bash. The Hosts dialog says so if it cannot find one. On
Windows you can instead pick the **Built-in (Windows, PowerShell)** scheduler
and need nothing at all; see below.

### Running inside WSL

Pick **This machine, inside WSL (no SSH)** to run the job in a WSL
distribution — which is where a calculation program installed "on Windows"
usually actually lives. Choose the distribution in the Hosts dialog, or leave
it empty for the default one.

Everything is Linux side: *Remote root* is a path in the distribution
(`/home/you/moleditpy_jobs`), the wrapper is the same bash script a cluster is
sent, and the helper queue works as it does anywhere else. Input files are
translated with `wslpath` and copied in; results are copied back out. A file
already inside the distribution (`\\wsl.localhost\Ubuntu\home\...`) is used by
its Linux path. A file WSL cannot name, such as one on a network share or in
another distribution, is streamed in through the command's input instead.

The distribution needs a real `bash`. A container image (`docker-desktop`) does
not have one, and Test Connection says which distribution is missing it.

### Running jobs one after another

Tick **Run after the job already queued on this host** and the job is held until
the previous one has finished. The wizard names the job it will follow and how
it will be held.

Each scheduler is told in its own language:

| Scheduler | Mechanism |
|---|---|
| SLURM | `#SBATCH --dependency=afterok:<id>` |
| PBS / Torque | `#PBS -W depend=afterok:<id>` |
| SGE / UGE | `#$ -hold_jid <id>` |
| None (background) | the wrapper waits for the previous job's process |

Submit again and the third job queues behind the *second*, not the first, so a
chain of any length lines up in order.

If the predecessor is still uploading, Job Manager waits for its queue ID
before submitting the next job. A failed upload or a timeout fails the dependent
submission with an explanation; it does not silently remove the dependency.
An explicitly selected **...even if that job fails** permits a predecessor
that has already failed before reaching the queue.

It matters most where there is **no queue** — including this machine — because
nothing else would stop two submissions starting at once and fighting over the
same cores. A job still waiting there shows as **HELD — After: job name** rather than RUNNING,
since its wrapper is alive but the calculation has not begun.

The waiting always happens on the host, never in MoleditPy: close the
application, log out, lose the network, and the chain keeps moving.

#### Manually holding a waiting job

For the built-in helper queue (Linux/Bash or Windows/PowerShell), select
**Hold** in the Job menu or open **Details** and press **Hold**. The job stays
on the host but does not start, even with Force enabled. Running jobs cannot
be held. A manual hold does not reserve a running slot, cores or memory.

The State column displays **HELD — Manual**, **HELD — After: job name**, or
both reasons. **Release** removes only the manual hold: the original After
condition, scheduled start and priority still apply. Release is disabled for
an After-only wait. Failed dependencies continue to show **BLOCKED** when the
scheduler retains the job.

In **Details**, **Apply Priority**, **Hold** and **Release** take effect
immediately. Name, fetch patterns, results folder and automatic download still
use **Save**. Queue controls are disabled for running jobs and read-only lists.
The full record shows the manual hold and all current hold reasons.

An older helper already running on the host must finish its queue before
manual holds become available. This prevents the old helper treating a held
predecessor as missing. Hold and Release do not suspend running processes.

#### When the job in front fails

The two mechanisms differ here, and the difference matters:

| Scheduler | A predecessor that fails or is cancelled |
|---|---|
| SLURM, PBS | the jobs behind it **never start** — `afterok` can no longer be satisfied |
| SGE | they run anyway — `-hold_jid` releases on the job ending, not on it succeeding |
| None (background) | they run anyway — `kill -0` stops matching the moment the process is gone |

If the scheduler retains such a job as PENDING, Job Manager shows it as
**BLOCKED**, names the failed predecessor, and writes a line to the log.
OpenPBS 23.06 instead automatically deletes an unsatisfied `afterok` dependent.
Its wrapper never runs or writes an exit-code sentinel, so Job Manager reports
**LOST** rather than claiming the calculation succeeded. Job Manager does not
cancel these jobs itself. Correct the input and resubmit the required jobs.

The whole chain is marked, not only the job immediately behind the failure: if
three jobs are queued in a line and the first fails, all the rest are stranded,
and each one gives its slot back rather than holding it for the session.

Tick **...even if that job fails** to ask for `afterany` rather than `afterok`,
which is right when the jobs are independent and only being serialised to share
a machine. The box appears only on SLURM and PBS; the other two release on the
predecessor ending regardless, so there is nothing to choose.

A new job never queues behind a job that is itself blocked: joining a dead
chain would strand it too.

Cancelling one job releases its dependents in the built-in helper queue by
default. For a native scheduler, existing dependency conditions are retained:
an after-success job may remain blocked after its predecessor is cancelled.
Use **Cancel the chain** when all of the dependent jobs should be cancelled.

You can still write a dependency by hand in *Extra directives* — anything you
put there lands in the directive block, ahead of the first command, which is
where a scheduler stops reading.

### Running on Windows, with nothing to install

Choose the scheduler **Built-in (Windows, PowerShell)** and the whole workflow runs
through PowerShell: the wrapper, the status checks, the cancel, and the
plugin's own housekeeping. Windows PowerShell 5.1 ships with the operating
system, so nothing needs installing; PowerShell 7 (`pwsh`) is used where both
are present.

The same scheduler works over SSH to a Windows machine: every command is sent
as base64 `powershell -EncodedCommand`, so it survives whatever the server's
default SSH shell is — `cmd` unless somebody changed it — and nothing in the
command can be mangled by a shell on the way.

The other schedulers all generate bash. On Windows that means Git Bash or a WSL
host — still supported, and still the right choice if you are submitting to a
Linux cluster from a Windows desktop, since the *cluster* is what runs the
script. The Windows scheduler is for the case where the Windows machine itself
is doing the computing.

Two differences worth knowing:

| | bash | Windows |
|---|---|---|
| A job you cancel | `FAILED (rc=143)` | `LOST` |
| A job killed by Task Manager | `FAILED (rc=137)` | `LOST` |

bash turns a kill signal into an exit code before the wrapper finishes, so the
outcome is recorded. Windows has no such signal: `TerminateProcess` stops the
process dead and nothing runs afterwards, so no exit code is written and the
job reads as `LOST` — which is what "the wrapper never finished" means
everywhere else in this plugin. The remote directory, the log and **Download**
all still work.

The helper queue works here too — a PowerShell runner rather than a bash one,
with the same queue, the same numbered scripts (`job_0001_<id>.ps1`), the same
core accounting, dependencies and pause. Choosing it is the same *Queueing*
setting on the host profile.

One limitation: if a command template ends with a bare PowerShell `exit N` and
no program ran before it, there is nothing left for the wrapper to read and the
job is recorded as failed. Ending a template with a program's own exit code
(the normal case) is read correctly.

## Running several jobs on a machine with no queue

`nohup` is not a scheduler. On a host with no queue, nothing stops five
submissions starting at once and fighting over the same cores and the same
memory. Job Manager offers two ways to fix that, chosen by **Queueing** on the
host profile.

| | Helper queue (default) | Chained lanes |
|---|---|---|
| Where the waiting happens | a small script on the host | the queue's own dependency, or the wrapper |
| Schedules on | cores, memory, and a job count | a job count only |
| A slot frees | the moment a job ends | when the whole lane reaches it |
| Cancel a job that has not started | yes, and its resources come back | it is bound to its predecessor |
| Leaves anything on the host | a directory, and a process while jobs run | nothing at all |
| Needs | a POSIX shell or PowerShell | nothing |

The helper is the default because it is the only one of the two that can
schedule on resources at all: chained lanes fix the order when you submit and
know nothing about cores or memory. A host profile saved before the helper
existed keeps chaining, so an upgrade does not move your jobs onto a different
scheduler unasked.

Both are offered only where there is no scheduler already. On SLURM, PBS or SGE
leave **Run at most** at *no limit*: the queue is doing this, and better.

### What the helper runs at once

Three dials, and they are not the same one:

- **Run at most** caps the *number* of jobs. Left at **no limit** — the default
  — the helper puts no ceiling on the count, and the two budgets below are what
  actually schedule. (Before v0.8.0 "no limit" reached the helper as *one*, so
  an untouched host profile ran strictly one job at a time and nothing on
  screen said why.)
- **Cores available** is the CPU budget. Each job asks for its preset's *CPUs
  per task*, and starts when that many are free.
- **Memory available** is the second budget, and usually the one that matters.
  Each job asks for its preset's *Memory*, and starts when that much is free.

Both are numbers you type. **Ask the host instead** hands the decision to the
helper, which reads the machine's own capacity — off by default, because what a
shared machine reports is all of it, not the share you are entitled to.

So an eight-core workstation with the defaults runs eight single-core jobs
together, or two four-core jobs, and queues the rest. The queue is strict FIFO:
a small job does not jump ahead of a large one that is waiting for room, which
would otherwise starve it. A job asking for more than the machine has is given
the whole machine rather than waiting for ever.

**Cores alone are not enough.** Two jobs asking for 90 GB each must not both
start on a 120 GB machine merely because the cores were free — overcommitting
CPU makes a calculation slow, overcommitting memory gets it killed hours in.
With a memory budget the second waits. A job that asks for no memory waits for
no memory, so nothing is held back by a field you left blank.

**Detect** fills both fields in from the host itself without handing the budget
over, so you can see the numbers and then lower them to leave room for other
users. It counts **physical cores, not hardware threads**: `nproc` reports
twelve on a six-core machine, and a budget of twelve would let two six-core jobs
thrash the same six cores. The helper uses the same count when you tick *Ask the
host instead*, so the dialog and the queue never disagree about the machine.

### The helper's life

Nothing is installed and nothing runs when there is no work. The first
submission creates `~/moleditpy_jobs/.moleditpy_runner/`, uploads the script
and starts it; it dispatches what fits, and **exits as soon as the queue is
empty**. The next submission starts it again. On a shared login node that
matters: there is no daemon of yours sitting there between batches.

The queue is plain numbered shell scripts — `job_0001_<id>.sh` — one per job,
each self-contained. You can read, reorder or empty it over plain `ssh` with
`ls` and `mv`, and a job that has run is still exactly the script that ran it.
Nothing needs this plugin to make sense of it.

**Nothing is cleaned up behind you.** Entries move into `done/` and stay there,
each job keeps its own directory (`<date>_<name>_<id>`, so two jobs of the same
name never land in one), and the helper script itself is named after a digest of
its contents — an upgrade adds a file rather than replacing the one a running
helper is executing. Delete what you no longer want, when you want.

### Chained lanes instead

Set **Queueing** to *Chain the jobs together* and the limit is kept with the
same dependency the scheduler (or the wrapper) already honours: submissions
over the limit are chained behind the **shortest** lane, so seven jobs at a
limit of two become two balanced queues of three and four rather than one long
chain behind a single job.

The limit applies whether or not you asked for chaining: a limit you can switch
off by unticking a box is not a limit, so where one is set the *Run after…*
checkbox steps aside and the wizard tells you which slot you are getting.

Jobs queued this way always use `afterany`: they are independent jobs being
serialised to share a machine, so one failure must not strand the rest of its
lane. Finishing the job at the head of a lane does not open a slot — whatever
was queued behind it takes that lane over. A job that is `BLOCKED` occupies
nothing, since it is never going to run.

### Memory and cores are read from your input

You already state both in the input file, so the wizard reads them when you add
one and fills *Memory* and *CPUs per task* in for you. The input's numbers also
replace those a preset filled in, the starred or last-used one included; an
input that states neither keeps the preset's. It never writes over a value you
have already typed.

A queue reserves *Tasks* × *CPUs per task* cores, so the input's cores are
shared among the tasks: 8 cores with *Tasks* at 2 give 4 CPUs per task. Cores
that the tasks cannot share evenly are rounded up (6 cores with *Tasks* at 4
request 8), and the wizard says so. For the other files of a batch the note
goes to the message list of the Job Manager window. **ORCA on SLURM** gets its cores as
*Tasks*, with one CPU each, because ORCA starts its own `mpirun` and Open MPI
takes one slot per SLURM task. *Tasks* typed by hand stay as typed.

| Program | Read from |
|---|---|
| ORCA | `%maxcore` × `%pal nprocs` (or `! PALn`) |
| Gaussian | `%mem`, `%nprocshared` |
| Psi4 | `memory 8 GB` (also `GiB`, `MiB`) |
| NWChem | `memory total 4000 mb` × *Tasks* × *CPUs per task* |
| Q-Chem | `MEM_TOTAL` |
| GAMESS | Not read: `MWORDS` is per process, and the process count is not in the input |

**ORCA's `%maxcore` is per core**, which is the trap here: `%maxcore 3000` with
`%pal nprocs 8` is a 24 GB job, not a 3 GB one. NWChem's `memory` is for each
process, also when it says `total`. Gaussian's `%mem` is a total
and is taken as one. Anything the wizard cannot read leaves the fields alone
rather than guessing.

Untick **Take these two from the input file**, under the same two fields, to
turn the reading off and type both by hand; ticking it again reads the file
already added. The choice is remembered between submissions. The **Command**
line is never written by any of this — it comes from the template dropdown, and
only into a command you have not edited — and the input file itself is never
modified.

### Holding the helper's queue

Where the *Queueing* setting is **Queue them with a helper on the host**, the
host profile grows a **Queue on the host** row:

- **Hold the queue** stops the helper starting anything new. Jobs already
  running are left alone — a pause that killed them would mean throwing away
  however long they have been going. The flag lives on the host, so it outlasts
  the dialog, the session, and the helper's own comings and goings: a helper
  that exits and is started again by the next submission finds the queue still
  held. Untick it to let things move again.
- **Apply limits now** sends all three limits to a helper that is already
  running. Submitting sends them too, so this is for changing your mind while
  jobs are queued — which is exactly when waiting until the next submission is
  no use. The helper re-reads them between jobs, so nothing restarts.
- **Detect** asks the host what it has and fills the two budgets in.

The box shows the queue's real state, read from the host when you select it.
A host set to ask for a password is left alone until you press **Test
Connection**, so that clicking a name in a list never raises a prompt.

### Starting a small job now

On a host with no queue system, **Force run: start now, ahead of the queue** on
the wizard starts the job the moment it reaches the host — past the job limit,
the core and memory budgets, and every job waiting there. It is for a quick
check that should not sit behind hours of work: it shares the machine with what
is already running, and the helper counts its cores until it ends, so what is
queued behind it waits a little longer.

A job already waiting can be started the same way: right-click it in the
monitor and choose **Force Run Now**. A job chained behind one that has not
finished cannot be forced, since it would run without what it waits for.

### Starting later

Tick **Do not start before** and pick a moment. The job is handed over
immediately — MoleditPy need not be running when it starts — and the scheduler
is told to hold it:

| Scheduler | Mechanism |
|---|---|
| SLURM | `#SBATCH --begin=now+3600` |
| PBS / Torque | `#PBS -a 202608072200.00` |
| SGE / UGE | `#$ -a 202608072200.00` |
| None (background) | the wrapper sleeps until that moment |

Useful for a nightly window, or for staying off a shared workstation during the
day. Chaining and a start time can be combined: "after that job, and not before
10 pm".

**Timezones.** The no-queue wait compares epoch seconds, and SLURM is told a
delay rather than a clock time, so both start at the instant you meant however
the cluster's clock is set. PBS and SGE have no relative form, so the plugin
formats the chosen instant on the submission host before uploading the script.
This uses one additional SSH command only for scheduled PBS/SGE jobs and respects
the timezone and daylight-saving rules at the target date. If that host cannot
format the date, submission stops with an error instead of queuing a wrong time.

## 4. Watch

The monitor polls every 120 s by default: one status query per host per cycle,
however many jobs you have. The timer stops when nothing is active.

You can go faster — down to 5 s — but under 30 s the toolbar shows **fast
polling**. On a shared login node that is the kind of thing admins complain
about; against your own workstation it is fine.

**Refresh Now** forces a cycle immediately (rate limited to once every 1 s).

**View ▸ Reload List** (`Ctrl+R`) asks a different question. Two Job
Managers open at once — a second MoleditPy window, or the standalone monitor
beside the plugin — share one `jobs.pmejdb`, and each holds the whole list in
memory. Saving merges, so neither loses the other's jobs, but neither *sees*
them either until it re-reads the file. Reload List is that re-read: a job
submitted, finished or removed in the other window appears here. Refresh Now
does not help, because a job this window has never heard of is not in the list
it asks the hosts about.

On a **Job Server** host, Reload List also asks the server for your jobs that
this list does not have — one submitted from the server's web page, or from
another computer signed in as the same user — and adds the ones still waiting
or running. From then on they are polled, tailed, cancelled and downloaded like
any other. Finished jobs are not brought in: nothing remembers that you removed
one from the list, so they would all come back on every reload. Open a finished
one through **Tools ▸ File Browser** instead.

The file re-read costs no network at all, so it is not rate limited (the Job
Server lookup is one request per server host). A job either window is
still uploading or downloading is left exactly as it is — the window doing the
transfer owns that record until it lands. The action is off while an archive or
a rebuilt list is on screen, where a count of what changed in the live list
behind it would describe nothing you can see.

Every submission is also asked about once, about 5 s after it is handed over,
whatever the interval says — that is the query that catches a job starting, or
finding out it never did, instead of leaving it reading SUBMITTED for the first
two minutes. Submit a batch and each of them gets that query, not just the
first.

### Sorting and filtering the table

The **No.** column numbers the current list by submission time, starting at 1
for the oldest job. The default sort is **No.**, descending (newest first),
matching **Submitted** order. Filtering or sorting another column keeps each
job's number; adding or removing jobs recalculates the list's numbers.
Job-list schema v2 saves this value as `number` on each job in both `.pmejdb` and legacy `.pmejbs`.
Older files remain readable: opening them calculates numbers in memory without
saving or converting the file. The next save writes schema v2. Saving a copy
or archive writes v2 to that destination and leaves the original file alone.

Click a column header to sort by it; click again to reverse. Text sorting is
case-insensitive, and numeric Queue IDs sort numerically. Elapsed and
Updated sort by their real value — seconds, a timestamp — not by the
formatted text, so "10m" does not come before "2m" and the newest job is not
decided by the digits its date happens to print. Type into the filter box
above the table to narrow it to jobs matching any column: a name, a host, a
queue id, a state.

### Being told when a job ends

The status bar counter (**Show the job count in MoleditPy's status bar** in
**Settings...** hides it; with no active job it reads **Jobs: none** in grey) and the icon badge both answer "how many are running",
which is a number you have to go and look at. For a calculation that runs for
hours the useful moment is the *transition*, so a desktop notification is
raised when a job finishes, fails, or disappears from the queue — naming the
job and the host.

On by default, unlike the badge: it is transient rather than a lasting change
to how MoleditPy looks. Untick **Show a desktop notification** in
**Settings...** to stop it. A desktop with no notification service simply shows nothing; the job
is tracked either way.

### The tray icon and the task bar

Once the plugin is tracking anything, it has an icon in the notification area.
Its dot is the state of the list: green while something runs, amber while
everything waits in a queue, red for a blocked chain or a failure you have not
looked at yet. Opening the monitor counts as looking. Hover for the counts;
click to open the monitor (on macOS a click opens the menu instead).

Right-click for the rest: **Open Job Monitor**, **New Job...**, **Host
Monitor...**, **Refresh Now**, the active jobs (choose one to open the monitor
with it selected, clearing a filter that would hide it), **Settings...**, and
**Quit MoleditPy**. Quit goes through MoleditPy's own close,
so unsaved work is still asked about, and Cancel there cancels the quit.

**Keep the Job Manager running after MoleditPy closes**, under **Desktop** in
**Settings...**, lets MoleditPy quit for real while the Job Manager stays. As it
closes, the Job Manager starts again on its own — the same package, run as a
separate small process with only its tray icon — and MoleditPy's own process,
with its 3D view and molecules, ends. The new icon says how many jobs it took
over, if any; polling, notifications, chat messages, auto-download and the web
monitor all carry on. Results are downloaded but not
opened, since there is no MoleditPy to open them in.

Its menu is the same, with **Open MoleditPy** and **Quit Job Manager** at the
bottom; its Settings has everything the plugin's has. A local API that was on
keeps being served: the tray process takes it over once the MoleditPy handing
over has let go of it. Opening MoleditPy — from there or any other way — takes the jobs back:
the plugin asks the tray process to stop and waits for it before reading the
job list, so the two never track the same jobs at once. Opening the standalone
Job Manager by hand while it runs brings up the tray process's own monitor
instead (see *Standalone* in the README).

It is handed over with no job active as well: the tray menu, and the web
monitor if it is on, are still worth having with the queue empty. Nothing is
handed over when you chose **Quit MoleditPy** from the tray, which means quit
everything. Off by default, since
closing the window has always ended the application.

**Only if the Job Manager was opened in that session**, just below it and on by
default, narrows it further: a MoleditPy in which you never opened the job
monitor or the host monitor closes as a whole, Job Manager included, even with
jobs still active. They are not lost — the next MoleditPy picks them up at
load. Untick it to hand jobs over whenever MoleditPy closes.

A MoleditPy packaged as a single executable has no separate Python to start the
tray process with. There the option keeps MoleditPy's own process alive with its
window hidden instead, and the menu gains **Show MoleditPy** to bring it back.
That only takes effect while the tray icon exists — a desktop with no
notification area could otherwise be left with a process nothing can reach.

When a job ends, the task bar button flashes (the Dock icon bounces on macOS)
until you look, unless MoleditPy is already in front. Untick **Flash the task
bar button** in **Settings...** to stop it.

On Windows the job monitor's own task bar button also carries a progress bar
for the current batch — every job that has been active since the list was last
idle. Five jobs with three ended is 60 %; a single job, or a batch where nothing
has ended yet, pulses. Yellow means a chain is blocked; red means a failure you
have not seen. Hovering the button shows the monitor's thumbnail with three
buttons under it: **Refresh now**, **New job** and **Host monitor**. MoleditPy's
own button gets the same progress bar only with **Show the job count on
MoleditPy's own icon** ticked in Settings, for the same reason the badge is off
by default. The count itself is Qt's badge: on Windows an overlay on the task
bar button, which Windows shows only while *Settings → Personalization →
Taskbar → Show badges on taskbar apps* is on; on macOS the Dock's red number;
on Linux only a launcher that implements the Unity launcher API, and only when
the application has a matching desktop file.

The monitor's title starts with the counts — `2 running, 1 queued - Job
Manager ...` — because the task bar and Alt+Tab cut a long title from the end.

### Being told somewhere else: Slack, Discord, Teams

A desktop notification reaches whoever is sitting at this machine, and a job
that runs overnight usually ends when nobody is. **Chat webhook...**, under
*When a job ends* in **Settings...**, posts the same sentence to a chat room
instead — which is what puts it on a phone.

Nothing is installed for it and no account is connected: you paste in a webhook
URL that your own workspace creates, and the plugin posts a JSON message to it.

**Slack.** In the workspace, *Settings & administration → Manage apps → Custom
Integrations → Incoming Webhooks* (or create an app at api.slack.com, enable
*Incoming Webhooks*, and *Add New Webhook to Workspace*). Choose the channel;
copy the `https://hooks.slack.com/services/...` URL it gives you.

**Discord.** Right-click the channel → *Edit Channel → Integrations → Webhooks
→ New Webhook*, then *Copy Webhook URL*. Paste it as it is — there is no
`/slack` suffix to add.

**Microsoft Teams.** Right-click the channel → *Connectors → Incoming Webhook →
Configure*, name it, and copy the URL.

**Anything else** that accepts an unauthenticated JSON POST — Mattermost,
Rocket.Chat, a script of your own — works too: it is sent `{"text": "..."}`.
Slack and Discord are recognised by their URL and sent the shape each of them
expects, since Discord reads `content` and rejects a body with fields it does
not know.

Paste the URL into **Chat webhook...** and press **Send a test message**: the
answer appears under the field, so a wrong URL is found now rather than when a
job ends at three in the morning. Press **OK** to keep it, then tick **Post to
a chat room** beside the button.

Saving a URL never starts the posting by itself — sending a job's name and the
host it ran on off this machine is a decision to make deliberately, so it is
off until that tick. Untick it to pause for a while without losing the URL;
clear the URL to stop entirely. It cannot be ticked before a room is set,
because a tick with nothing behind it would claim messages are going out while
none are. Both live in Settings next to **Show a desktop notification**, which
remains the switch for being told at all —
untick that and neither the desktop nor the room hears anything.

Every ending is reported, not just the happy one: *finished*, *failed*,
*was cancelled*, and *disappeared from the queue* all arrive, which is what
makes the phone worth reaching for at all. What is sent is one line — the job's
name, what became of it, and the host it ran on. A submission that fails
outright is not among them: that happens while you are still in the wizard, and
it is shown there.

The URL is a password in effect: anyone holding it can post to that room, and
it is stored in `~/.moleditpy/job_manager/settings.json` in the clear, so use a
webhook you can revoke in the workspace.

### Hosts at work

**Host Monitor...**, beside *Refresh Now*, opens a live panel: one card per
host with its CPU use, its memory, and a graph of each over the last couple of
minutes. The CPU graph is full when the machine is, which is what a full
machine means — not some arbitrary hundred.

Under the host's address each card also prints the three load averages the
machine itself keeps — the last 1, 5 and 15 minutes — so a busy host tells you
whether it is ramping up or winding down, which the single instantaneous
reading above it cannot. Windows hosts keep no such average and show none.

Each card shows two bars by default -- load against the core count, memory
against the machine -- because the question the panel is opened for is "is
there room on that machine?", and a bar answers it from across the room. Green
while there is room, amber near full, red at full. **Double-click a card** for
the last two minutes as a graph: green for load, blue for memory. Cards stack
into as many columns as the window is wide enough for. **View ▸ Show History**
toggles graphs on every card, and **View ▸ Dark Colours** recolours
this window alone, for a panel left up on a second screen.

It asks each host one small command every **2 seconds** (adjustable, 1-60), and
**only while that window is open**. Closing it stops the timer and hands every
connection back, so a Job Manager left open overnight costs a login node
nothing on its account. The connection is held while the window is up rather
than rebuilt per sample: at that cadence, reconnecting would cost more than the
measurement.

A host that does not answer says so on its own card and the others carry on. A
host set to prompt for a password is skipped entirely — a panel that opens
should not raise a password dialog.

### Rebuilding a list from a folder

**Rebuild from Folder...** makes a job list out of results that were never
tracked here: fetched by hand, copied off a cluster, produced before this
plugin was installed, or left behind by a list that was cleared.

Every directory below the folder that holds calculation outputs becomes one
record — named after the input file where there is one, dated from the files
themselves, and carrying the exit code where this plugin's own sentinel is
still there. The list is written into that folder as `rebuilt_<date>.pmejdb`,
so it travels with the results, and it is marked reconstructed: read only,
for the reasons above.

A folder that holds a job's record (`.moleditpy_job_<job id>.json`, see
[DATA_FILES.md](DATA_FILES.md#the-record-beside-each-job)) comes back whole
instead of inferred: name, host, queue id, preset, note and note history, and
its outcome from the sentinel or the record's own history. The host profile is
found again by id, else by the same machine and account, else by the same Job
Server. A directory shared by several jobs gives one record per job, each with
the outputs named after its input.

### Restoring jobs from a host

**Restore from Host...** asks one host for every record under its job root and
takes those jobs back into the live list, for a list that was lost or cleared
or a second computer. They come back as ordinary jobs, polled and fetched like
any other. A finished job comes back finished, read from its sentinel, without
a notification or a download; one still running is left to the next poll. A job
already in the list is not added twice. On a Job Server the server's own job
list is asked instead, finished jobs included.

Only directories under the host's root are searched, two levels down: a job run
in a directory you chose elsewhere is not found there, but its record is still
beside it and comes along with its results.

### Writing records from a job list

**Write Job Records...** puts each job's record beside its files, from whatever
list is shown — the live list, an opened `.pmejdb`/`.pmejbs`, or an archive. It
is for jobs submitted before records existed, or a list kept on another
computer. The selected jobs are written, or every job when none is selected,
into any of:

* each job's results folder on this computer;
* each job's directory on its host (one connection per host; a host that cannot
  be reached is counted, not fatal — a Job Server writes its own record);
* another folder the results were moved to. Each job is matched to its folder
  there by the folder name it was downloaded into, then by the files it
  downloaded. One that matches nothing gets `.moleditpy_job_<id>.json` in the
  chosen folder itself.

A record already there is extended, not replaced, and the list itself is not
changed.

## 5. Results

**SSH Terminal**, beside **Host Monitor**, opens a native system terminal in an
SSH host's home directory; choose a host when more than one is configured. It
remembers the last confirmed host locally and preselects it next time. Cancelling
the chooser preserves the previous choice. The toolbar places **SSH Terminal**
before **Host Monitor**. It does not depend on the selected job. A job's right-click menu offers **SSH
Terminal Here** for that job's remote directory instead. Sessions use the
configured SSH port, key, jump host, and SSH options, and authenticate in the
terminal. A real PTY supports full-screen programs, resizing, and Ctrl+C without
additional Python packages. Closing Job Manager leaves the terminal independent.

Automatic download is **off by default**: results stay on the host until you
ask for them, and *Download results automatically when the job ends* in
Settings or in the wizard turns it on. With it on, when a job reaches DONE or
FAILED, matching files come back by themselves — **next to the input file** by default,
which is where you are already working. Untick *...next to the input file* on
the wizard and they go to `~/.moleditpy/job_manager/downloads/<timestamp>_<name>/`
instead, which is also where a job with no local input to sit beside puts them.

Each file arrives under a `.moleditpy-part` name and is renamed once the
transfer finishes, so a download cut off half way never leaves a truncated
`.out` sitting in your working directory under its real name.

A `.txt` result opens in the plugin's own text window rather than in
MoleditPy. In **Job Files** and **File Browser**, double-click a non-binary file to view its text,
or use **Open in Text Viewer**. The browser and text viewer are modeless, so
you can keep browsing while reading a file. **Open in MoleditPy** explicitly
uses the host's file opener and closes the browser. The wider browser keeps its
buttons on one row with enough room for their labels. Every text window has
**File > Save As** (Ctrl+S) and **File > New** (Ctrl+N).

A file's Text Viewer shows line numbers and the cursor position, and offers **Open**
(Ctrl+O, or drop a file on it), **Print** (Ctrl+P), **Go to Line** (Ctrl+G) and
zoom (Ctrl++, Ctrl+-, Ctrl+0). In Edit Mode it adds Undo, Redo, Cut, Paste,
Delete, **Replace** (Ctrl+H) and overwrite with the Insert key.

A file's Text Viewer is read only until **File > Edit Mode** (Ctrl+E) is on. Then
**Ctrl+S** overwrites the file and **Ctrl+Shift+S** is Save As; closing, reloading
or leaving Edit Mode with unsaved changes asks first, and so does overwriting a
file something else has changed since it was opened. A file keeps its encoding,
byte order mark and line endings, shown beside the buttons. **File > Save Encoding**
and **Save Line Endings** choose others; **Reopen with Encoding** reads it again as
another when the detection guessed wrong. The whole file is shown however large it
is, and Save As of an unedited file copies the whole file exactly.

A file's Text Viewer also
has **Open in MoleditPy**: it passes the original file to the editor and closes
both the viewer and the file list it came from. Cancelling or refusing the
open leaves both windows open. Plain `.txt` files keep this button disabled to
avoid OpenBabel treating arbitrary text as molecules. **Ctrl+F** searches the
text — Enter or F3 for the next match, Shift for
the one before. The same window shows **Log** and **Details**.

When a job was submitted with **Open the results in MoleditPy when they arrive**
ticked, the most interesting file — `.out`, then `.log`, `.fchk`, `.hess`,
`.xyz` — is handed to the application's file openers when the automatic
download at the job's end finishes, which is how ORCA Result Analyzer and the Gaussian analyzers pick it
up. The box is in the submit wizard, below automatic download. It starts
unticked unless **Settings → Submit** says otherwise, and is kept with the job,
so Resubmit and a saved preset carry it. A download you start yourself —
**Download...**, or opening a file Job Files has not fetched yet — is
opened only by what you used, never a second time.

Opening a result clears the editor first, so what you are looking at is the
result and nothing else — the molecule you submitted does not stay on the 2D
canvas beside a 3D view of what came back. You are asked about unsaved work
exactly as **File > New** would ask, and answering Cancel leaves both your
document and the result alone.

**Log** reads the last 200 lines of the running job's log without
downloading anything.

## 6. Resubmit

**Resubmit** reopens the wizard with the same host, the same inputs and the
preset *as it was when that job ran* — the snapshot survives editing or deleting
the named preset. Adjust anything and submit again.

**It is a new job, and the old one is left alone.** Resubmitting gets its own
job id, so it gets its own remote directory: the previous run's inputs, log,
outputs and exit code all stay exactly where they were, and its queue entry
stays in `done/`. Nothing is reused and nothing is written over — including
when you resubmit within the same second as the original, which used to land
both runs in one directory.

This holds when the helper has stopped in between, which is the normal state
between batches: the queue directory and the dispatch counter live on the host,
not in the helper, so the next submission starts a fresh helper and takes the
*next* number rather than beginning again at one.

## 7. Keeping, exporting and clearing the list

The **File** menu deals with the list as a whole. The toolbar keeps **New Job**,
**Refresh Now** and **Host Monitor** visible. Selected-job operations are in the
**Job** menu, **Job Actions** dropdown and the row's context menu; **Job Files**,
**Download**, **Log** and **Details** also have buttons below the table.
**Log** sits at the left end of that row. The button a double-click on the
selected job would press — **Details** for a waiting job, **Log** for a
running one, **Job Files** for a finished one — is tinted light green.
**Job Files** needs no download or mirror: it lists the job's directory on the
host beside any files already downloaded, and opening a file that is only on the
host downloads it first. Downloaded files show at once; the host's files join them
when its listing arrives, and stay out only if the host cannot be reached. **Download** remains the
way to fetch several files at once or choose a folder.
In **Job Files** and **File Browser**, folders come first and start closed;
the folder holding the job's main output is opened for you. The main output is
chosen by type first (`.out`, then `.log`, ... `.xyz`), and among files of one
type the one nearest the job directory. Click a column header to sort by
name, size, type or location, and again to reverse it; folders stay on top.
**Tail File** and the **Download** chooser list the same way, folders first
and closed, opening only the folder of the file picked for you or of a ticked
file; a filter opens every folder with a match.
Host profiles and preferences are under **Tools ▸ Hosts...** and **Tools ▸ Settings...**.
On a narrow window, toolbar operations that do not fit are available from the
arrow at the toolbar's right edge.

In **Details**, **Full record and script** shows the saved job record and
submission preset, including priority, force run, force chain, the preceding
job and its completion condition, scheduled start, timestamps, download status,
file paths and Job Server identifiers when present. The current host profile
is labelled separately from the submission snapshot. The generated script is
at the end of the record.

| File menu action | Does |
|---|---|
| **Default List** | Returns to the plugin's usual live list |
| **Open List...** | Opens a saved `.pmejdb` or legacy `.pmejbs` list (`Ctrl+O`) |
| **Rebuild from Folder...** | Builds a read-only list from calculation outputs on disk, from job records where present |
| **Restore from Host...** | Takes back into the live list every job a host still has a record of |
| **Write Job Records...** | Writes each job's record into its results folder, its host directory or another folder |
| **Save As...** | Offers SQLite `.pmejdb` and legacy JSON `.pmejbs` snapshots, both openable again |
| **Convert to Job Database...** | Enabled for the current legacy list; verifies a DB, archives the original file, then switches tracking |
| **Export CSV** | One row per job — state, exit code, timings, remote and local paths, the command |
| **Load Archive...** | Opens a previously cleared list |
| **Clear List...** | Empties the table, after saving it to `archived/` |

**Clearing never deletes.** The current list is written to
`~/.moleditpy/job_manager/archived/jobs_<date>_<time>.pmejdb` first, because a
job's remote directory is often the only way back to results still sitting on
the cluster. If any jobs are still active, the confirmation says so — clearing
stops tracking them but cancels nothing.

Archives are never removed automatically. **To delete one permanently, open the
archived folder** in your file manager; the read-only banner shows its path.

### Opening a job list

Open saved lists with **File ▸ Open List...** (`Ctrl+O`) or **File ▸ Load Archive...**
in the Job Manager, **File ▸ Import** in the main window (the
plugin registers both `.pmejdb` and `.pmejbs` with the application), or by dropping the file onto
the Job Manager window.

What happens next depends on the file, not on where it sits:

* **Marked archived** (written by Clear List) — shown **read only**. Actions that
  change a job or contact its host are disabled, because its queue id is stale
  and its remote directory may be long gone. **Details** still shows its record.
  **Back to current jobs** returns you to the live
  table.
* **Marked reconstructed** (written by Rebuild from Folder) — shown read only
  as well, and for a stronger reason: those records were read off a disk, so
  there is no host, no queue id and no remote directory behind any of them.
  Results can be opened from such a list; nothing in it can be submitted,
  cancelled, resubmitted or polled.
* **Not marked either** (an export, a backup, a colleague's file) — offered as
  the list to work in. Accept and it becomes the file every later change is
  written to, with a banner naming it. This lasts for the session only: a
  restart comes back to your usual list, and **File ▸ Default List** switches
  back immediately.

The flag lives inside the file, so a cleared list stays read-only after being
moved, copied or mailed on.

### Job database and legacy formats

New lists use SQLite **`.pmejdb`**, both for internal storage and saved/shared
files. The DB schema version is stored inside the file; changing that version
does not require another extension. Job records retain their version 2 fields,
including `number`, nested presets, commands and paths. Settings and credentials
are separate. Save As can also write legacy JSON **`.pmejbs`**; CSV remains a report.
Both job-list extensions support File Import and drag-and-drop. An empty new DB
can be saved and opened too. Use Save As for a consistent copy while tracking;
completed exports have no WAL sidecars. Share the exported file, not a live DB
across computers through network/synchronization folders.

Existing `jobs.pmejbs` and `jobs.json` stay active in JSON format. Opening,
reloading and ordinary job updates never change their format. To migrate, close
other windows using that legacy list and choose **File ▸ Convert to Job Database...**.
The action is enabled only for legacy lists, and waits for uploads/downloads to
finish. Conversion refuses to overwrite an existing DB, verifies the new database,
keeps the original bytes in `archived/jobs_<date>_legacy.pmejbs` (or `.json`), then
switches tracking to the DB. Converted default lists remain the default after a
restart; an external list still applies only for this session. Legacy conversion
backups are read-only while in this archive folder. Failures before publication
leave the original active file untouched.

Save As offers both formats without switching the active list. No file is
converted or saved merely by reading it.

## Reading job states

| State | Means |
|---|---|
| `SUBMITTED` `PENDING` | queued |
| `RUNNING` `COMPLETING` | on a node |
| `DONE` | wrapper finished, exit code 0 |
| `FAILED` | wrapper finished, non-zero — the code is shown in the table |
| `CANCELLED` | you cancelled it |
| `LOST` | gone from the queue with no exit code recorded |
| `HELD` | manually held, or waiting for an After predecessor; the reason names Manual, After, or both |
| `BLOCKED` | somewhere behind a job that failed, under a dependency the queue can never satisfy — it will not start |

`FAILED (rc=143)` is the signature of a job the scheduler killed: 143 is
`128 + SIGTERM`, i.e. walltime exceeded, preemption or a node drain. `130` is
Ctrl-C / SIGINT, `129` is SIGHUP.

`LOST` means the job left the queue without the wrapper writing its exit code —
killed hard (`SIGKILL`, OOM killer), the node fell over, or the job directory
vanished. The remote directory is still listed in the tooltip; **Download** and
**Log** still work, and the log usually says why.

A job can also read `LOST` when it did finish: the exit-code file was not
visible yet when the poll looked, which a networked filesystem can do for a
moment. Right-click it and choose **Re-check State** to ask the host again — a
job found finished is corrected and downloaded as usual, and either way the
window says what was found. On a host with the helper queue the poll already
reads the helper's own record of the exit code before calling a job `LOST`.

## What it does not do

**No workflow graph.** Chaining is a straight line: each job waits for exactly
one predecessor. There is no fan-out, no "run C after both A and B", and no
retry on failure. For anything branching, write the dependency by hand in
*Extra directives* — `#SBATCH --dependency=afterok:12345,afterok:12346` — which
Job Manager passes through, ahead of the first command, and then tracks
normally.

**The helper queue is not a batch system.** It is FIFO with two resource
budgets and one-predecessor dependencies -- no priorities, no backfill, no
fair share, no reservations, and no accounting. It exists so a workstation
does not thrash, not to replace SLURM.

**No file browser.** Fetch patterns decide what comes back.

**No allocation or accounting queries** — no `sacct`, no `sinfo`, no quota.

### Remote disk is yours to reclaim

Job Manager never deletes anything on a host. Cancelling a job, removing it
from the list, pruning old rows or clearing the whole table all touch the
plugin's own records only — the remote directory, its inputs, its log and its
outputs stay exactly where they are.

That is deliberate: a job directory is often the only way back to results still
on the cluster, and losing it because a row left a table would be the wrong
trade. It does mean the space is never reclaimed for you. `~/moleditpy_jobs/`
is an ordinary directory; delete from it whenever you like, including while the
helper is running — it only ever reads what is under `.moleditpy_runner/`.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| "SSH authentication failed... batch mode" | The OpenSSH backend cannot answer a password prompt. Use a key or agent, or switch the host to the paramiko backend |
| "Host key verification failed" | Unknown host. Accept the fingerprint when offered, or `ssh` in once by hand |
| Submitted, but no queue id | The submit command printed something unexpected. The job may really be queued — check with `squeue` before resubmitting |
| Everything `LOST` right after submitting | The scheduler on the host profile does not match reality (e.g. SLURM selected on a PBS site) |
| Nothing downloads | The fetch patterns match nothing. Press **Download**: it lists what is actually in the job directory and ticks what matched, so a wrong pattern is visible rather than silent |
| `job.log` is not among the results | Deliberate: it is the wrapper's own log, not the calculation's output, and is never downloaded. **Log** reads it on the host |
| A custom command you saved is not in the dropdown | See below |
| Results in a sub-directory are not fetched | A pattern only reaches as deep as it is written. `*.out` means the job directory; use `scratch/*.out`, `*/*.out`, or `**/*.out` for any depth |
| Poll errors, then silence | Per-host backoff, up to 15 minutes (2 for a Job Server). **Refresh Now** clears it |
| "Cannot find myserver.local: its name did not resolve" | A `.local` name is looked up by multicast on the local network, and on Windows that lookup drops out now and then. Job Manager retries within 2 minutes; a fixed IP address for the server (a DHCP reservation on the router) avoids it |
| Jobs sit at `PENDING` on the helper and nothing starts | The queue is held (**Hold the queue** in Hosts…), or the job in front needs more cores or memory than are free. The helper is strict FIFO, so a small job behind a large one waits with it |
| Only one job runs at a time on the helper | **Run at most** is set to 1, or the budgets are smaller than two jobs need. **Detect** shows what the machine actually has |
| A job asks for more memory than the machine has | It is given the whole machine and runs alone, rather than waiting for ever |
| The helper is not running between batches | By design: it exits as soon as its queue is empty and the next submission starts it again |
| The wizard filled in a memory figure you did not expect | It was read from the input. ORCA's `%maxcore` is **per core**, so it is multiplied by `%pal nprocs`. Overwrite the field and it is left alone |
| `command not found` for something that works when you ssh in | See below — it is almost always the guard at the top of `~/.bashrc` |
| "SSH authentication failed" on a host that needs a password | The OpenSSH backend cannot answer a prompt. Switch that host to paramiko — see below |
| Hosts at Work times out, or the host drops in and out | OpenSSH opens a new connection per sample and the far end throttles them. Raise the interval or use paramiko — see below |
| Web monitor: **Run** reports Tailscale is not ready, or used to sit there | HTTPS is not enabled for your tailnet, so `tailscale serve` has no certificate to obtain. Enable it once: admin console ▸ DNS ▸ HTTPS Certificates ([kb/1153](https://tailscale.com/kb/1153/enabling-https)). Tailnet-wide, so it needs an admin of that tailnet |
| Web monitor page says "reconnecting…" and never loads data | Fixed in 1.5.1. The page's own `fetch` was blocked by its Content-Security-Policy, so no poll ever left the browser. Update the plugin |
| Web monitor is not reachable from another machine | Expected until you publish it: the socket is `127.0.0.1` only. `tailscale serve --bg --https=<port> <port>`, or the **Run** button, is what exposes it |

### OpenSSH or paramiko?

Both are real SSH. The difference that matters is what happens between two
commands.

| | **OpenSSH** (default) | **paramiko** (optional) |
|---|---|---|
| Needs installing | No — uses the `ssh` already on your machine | Yes: `pip install paramiko` |
| Key / agent authentication | Yes, and your whole `~/.ssh/config` | Yes — keys, agent, `IdentityFile` from `ssh_config` |
| Password authentication | **No.** It runs in batch mode, so it cannot answer a prompt | Yes, held in memory for the session and never written to disk |
| `ProxyJump` / jump host | Yes | No — use OpenSSH for those hosts |
| Between commands | A new `ssh` process, TCP connection, handshake and authentication **every time** | One session, kept open and reused |

That last row is the one people meet. Every command this plugin runs over
OpenSSH is a fresh login, which is fine at a two-minute polling interval and
expensive at a two-second one — so **Hosts at Work** defaults to sampling an
OpenSSH host every 10 s and a paramiko host every 2 s. If a host there reports
`remote command timed out` or drops in and out, that is usually the far end's
`sshd` rate-limiting a burst of connections (`MaxStartups`), not a broken host.

The usual remedy elsewhere is OpenSSH's `ControlMaster`, which multiplexes many
commands over one connection — but **Windows' OpenSSH does not implement it**,
so on a Windows client it is not available at all.

So:

- **A key and no live monitoring**: OpenSSH. Nothing to install, `ssh_config`
  and `ProxyJump` work.
- **Watching hosts live, or a password-only host**: paramiko. One kept session
  makes fast sampling cheap.
- **Timeouts in the host panel**: raise the interval, or switch that host to
  paramiko. The panel already backs off a failing host rather than retrying
  every tick.

### A saved command template does not appear

The **Template...** dropdown is rebuilt in this order: the host's own saved
templates, then the ones for every host, a separator, the built-in list, and
the actions at the bottom. A template you saved and cannot see is almost always
one of these:

- **You saved it for another host.** A template saved for one host appears only
  while that host is selected. **Manage templates...** with the Host filter on
  *All* shows every one.
- **You saved it under a name that already existed.** Saving replaces a
  template of the same name and host rather than adding a second one, so the
  list gets no longer.
- **The command field was empty when you saved.**
  Nothing is saved without a command, and the dialog says so rather than
  writing an empty entry.
- **You are looking at a different MoleditPy installation.** Templates live in
  `~/.moleditpy/job_manager/settings.json` under `command_templates`, outside
  the plugin folder, so they survive plugin updates — but they are per user
  account, not per project.

To check what is actually stored:

```bash
python -c "import json,os;print(json.load(open(os.path.expanduser('~/.moleditpy/job_manager/settings.json')))['prefs'].get('command_templates'))"
```

Saving a template keeps the **fetch patterns** with the command, so a template
saved for a program brings back that program's files. A template saved before
this was true has no patterns of its own and leaves the field alone.

### The wizard did not fill in the fetch patterns

Choosing a program from **Template...** fills them in for that program — ORCA
writes `.gbw` and `.hess`, Gaussian `.chk` and `.fchk`, VASP files with no
extension at all. It leaves the field alone once you have edited it, because a
field you have changed is a decision.

For an unambiguous extension the template is applied automatically when the
file is added. `.inp` is not one of them: ORCA, CP2K and GAMESS all use it, so
the wizard offers the three rather than guessing.

### "command not found", but it works when I ssh in

The job runs `moleditpy_run.sh` through a shell that is **not interactive**, and
that one difference is behind nearly every one of these.

**1. Your `~/.bashrc` stops before your line.** The stock Debian and Ubuntu file
opens with:

```bash
# If not running interactively, don't do anything
case $- in
    *i*) ;;
      *) return;;
esac
```

Sourcing that file from a job returns at line 6. Everything below — including
the `export PATH=...` you added at the bottom — never runs. Ticking
**Environment** does not help, because the file itself declines to do anything.
Logging in by hand works because *that* shell is interactive.

Confirm it, and see exactly what the job sees:

```bash
ssh myhost 'shopt -s expand_aliases
  [ -f /etc/profile ] && . /etc/profile
  [ -f ~/.bash_profile ] && . ~/.bash_profile
  [ -f ~/.profile ] && . ~/.profile
  [ -f ~/.bashrc ] && . ~/.bashrc
  type mycommand; echo "PATH=$PATH"'

ssh myhost 'grep -n "case \$- in" ~/.bashrc; grep -n mycommand ~/.bashrc'
```

A definition *below* the guard's line number is the whole story. Three fixes, in
order of reliability:

1. **Put the export in the host's Login commands** (Hosts… → Advanced). It runs
   unconditionally, in the job script and around every command sent to the host,
   and depends on no dotfile at all.
2. **Move the export above the guard** in `~/.bashrc` — fixes it for every tool
   you drive over SSH, not just this one.
3. **Move it to `~/.bash_profile` or `~/.profile`**, which carry no such guard
   and which **Environment** also reads.

**2. It is an alias.** Bash expands aliases only in an interactive shell, so
`alias myorca=...` is read as a plain word. The preamble now sets
`shopt -s expand_aliases` before sourcing, which makes aliases work — provided
they are reached at all, i.e. provided (1) is not also in the way. A shell
*function* has never needed this.

**3. It is on `PATH` only for a login shell.** Site software often lives behind
`module`, whose own initialisation is in `/etc/profile.d`. **Environment** reads
`/etc/profile`, which reads those — so tick it, then `module load ...` in
**Login commands**.

**4. The name resolves to the wrong program.** `type -a orca` on a Linux desktop
usually reports `/usr/bin/orca` — the GNOME **screen reader**. A job calling it
prints "The following are not valid: <file>" and "Cannot start the screen reader
because it cannot connect to the Desktop", then exits 1 with no output file. Use
the absolute path, which ORCA requires anyway for `%pal nprocs > 1`.
