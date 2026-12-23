"""The remote runner again, for a host with no POSIX shell.

Same queue, same rules, same guarantees as :mod:`remote_runner` -- numbered
self-contained scripts, claim-by-move, exit as soon as the queue empties, and
the re-check after releasing the lock that makes exiting safe. Only the
language differs, and the constants and the naming are shared rather than
copied, so the two cannot drift apart on what an entry is called.

What PowerShell forces to be different:

**``$pid`` is taken.** It is an automatic variable holding *this* process's id,
so a job's pid is never stored in it -- a runner that overwrote ``$pid`` would
reap whichever process happened to match.

**``&&`` does not exist** in Windows PowerShell 5.1: it is a parser error, not
a no-op, so every sequence is ``;`` and every conditional is spelled out.

**Move-Item fails when the destination exists**, which is what makes claiming a
job safe here: two runners cannot both move the same entry out of ``queue``.

**Liveness is ``Get-Process``, not ``kill -0``.** A pid that has been reused by
the operating system would look alive; the lock's pid is written by the process
that started the runner, so the window for that is a few milliseconds at
startup rather than the life of the queue.
"""

from __future__ import annotations

from typing import List, Optional

from .remote_runner import (
    AFTER_TAG,
    CORES_NAME,
    CORES_TAG,
    entry_cores,
    FORCED,
    NOT_QUEUED,
    VERSION_NAME,
    MEMORY_NAME,
    MEMORY_TAG,
    PRIORITY_DIR,
    PRIORITY_TAG,
    PAUSED_NAME,
    REQUIRE_SUCCESS_TAG,
    RUNNER_LOG_NAME,
    RUNNER_POLL_SECONDS,
    SEQUENCE_NAME,
    SLOTS_NAME,
    STATUS_BLOCKED,
    SUBDIRS,
    FORCED_DIR,
    GPU_DIR,
    GPUS_NAME,
    GPUS_TAG,
    LOCK_START_GRACE_MINUTES,
    require_entry,
)
from .schedulers.windows import ps_quote
from .models import MAX_PRIORITY, MIN_PRIORITY, validate_priority

#: The unversioned name, as in the bash flavour: kept for the harnesses and
#: for a runner left by an older plugin. What is written and started is
#: :func:`runner_script_name`.
RUNNER_SCRIPT_NAME = "moleditpy_runner.ps1"
#: Queue entries are PowerShell scripts here.
ENTRY_SUFFIX = ".ps1"

#: How the runner starts a job, and how the plugin starts the runner.
_PS_ARGS = "'-NoProfile','-ExecutionPolicy','Bypass','-File'"
#: PowerShell 7 must launch its children with pwsh; Windows PowerShell uses
#: powershell.exe. Resolve from the current interpreter so a host that selects
#: one never silently starts the other.
_PS_SHELL = (
    "if ($PSEdition -eq 'Core') { Join-Path $PSHOME 'pwsh.exe' } "
    "else { Join-Path $PSHOME 'powershell.exe' }"
)


#: The GPU half of the helper, as in the bash flavour: one function per line so
#: :func:`force_command` can carry it too. ``Select-Gpus <want> <total>
#: <forced>`` returns the device list, lowest free first, or $null when too few
#: are free; a forced job shares the lowest busy ones instead of starting short.
#: nvidia-smi is looked for under NVSMI as well, where older drivers leave it
#: off PATH.
_PS_GPU_FUNCTIONS = (
    "function Get-TotalGpus { "
    f"$v = Get-Content -LiteralPath {ps_quote(GPUS_NAME)} -ErrorAction SilentlyContinue "
    "| Select-Object -First 1; if ($v -match '^\\d+$') { return [int]$v }; "
    "$smi = Get-Command nvidia-smi -ErrorAction SilentlyContinue | Select-Object -First 1 "
    "-ExpandProperty Source; if (-not $smi) { "
    "$smi = Join-Path $env:ProgramFiles 'NVIDIA Corporation\\NVSMI\\nvidia-smi.exe'; "
    "if (-not (Test-Path -LiteralPath $smi)) { return 0 } }; "
    "try { return @(& $smi -L 2>$null | Where-Object { $_ -match '^GPU ' }).Count } "
    "catch { return 0 } }",
    "function Get-JobGpus($path) { "
    "foreach ($line in (Get-Content -LiteralPath $path -ErrorAction SilentlyContinue)) { "
    f"if ($line.StartsWith({ps_quote(GPUS_TAG)})) {{ "
    f"$v = $line.Substring({len(GPUS_TAG)}).Trim(); "
    "if ($v -match '^\\d+$') { return [int]$v }; return 0 } }; return 0 }",
    "function Select-Gpus($want, $total, $forced) { $taken = @{}; "
    "foreach ($f in @(Get-ChildItem -LiteralPath 'running' -File -ErrorAction SilentlyContinue)) { "
    f"$d = Get-Content -LiteralPath (Join-Path {ps_quote(GPU_DIR)} $f.Name) "
    "-ErrorAction SilentlyContinue | Select-Object -First 1; "
    "if ($d) { foreach ($n in ($d -split ',')) { if ($n -match '^\\d+$') { $taken[[int]$n] = $true } } } }; "
    "$free = @(); $busy = @(); for ($i = 0; $i -lt $total; $i++) { "
    "if ($taken.ContainsKey($i)) { $busy += $i } else { $free += $i } }; "
    "if ($free.Count -lt $want -and -not $forced) { return $null }; "
    "return ((@($free) + @($busy) | Select-Object -First $want) -join ',') }",
)


#: Where this process now is, as a full path with "~" resolved. Set-Location
#: and the other cmdlets understand a leading "~"; the ``-File`` of a new
#: PowerShell does not, and a remote host's default root starts with one -- so
#: every path handed to a new process is built from this, after Set-Location.
_PS_HERE = "$__moleditpy_dir = (Get-Location).ProviderPath"


def _file_argument(expression: str) -> str:
    """A path as an element of ``Start-Process -ArgumentList``.

    The elements are joined with spaces and nothing is quoted on the way, so a
    path with a space reached the new process cut off at it. The double quotes
    are part of the argument, for the new process to read.
    """
    return f"('\"' + (Join-Path $__moleditpy_dir {expression}) + '\"')"


def _join(*parts: str) -> str:
    """Join a Windows path, tolerating either separator on the way in.

    The head is taken from what survives the empty-segment filter, not from
    ``parts[0]``: reading it from the raw arguments while numbering the rest
    from the filtered list meant an empty first part silently swallowed the
    segment after it -- ``_join("", "status", "e.ps1")`` gave ``\\e.ps1``, a
    queue status file addressed to the root of the drive. No caller passes one
    today, which is exactly why it would have gone unnoticed.
    """
    kept = [str(part).replace("/", "\\") for part in parts if part]
    if not kept:
        return ""
    # Only the head may keep a leading separator, or a drive-absolute path
    # would be turned into a relative one.
    return "\\".join([kept[0].rstrip("\\")] + [part.strip("\\") for part in kept[1:]])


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

    The header is comments, exactly as in the bash flavour, so the runner reads
    the same tags and the script still runs by hand. The exit code is written
    to ``status/<entry>`` because the runner has no other way to learn it: the
    wrapper's own sentinel lives in the job directory.
    """
    status_path = _join(directory, "status", entry)
    lines = [f"{PRIORITY_TAG} {validate_priority(priority)}"]
    if job_name:
        lines.append("# MoleditPy job: " + " ".join(str(job_name).splitlines()))
    lines.append(f"{CORES_TAG} {entry_cores(cores)}")
    if int(memory_mb or 0) > 0:
        lines.append(f"{MEMORY_TAG} {int(memory_mb)}")
    if int(gpus or 0) > 0:
        lines.append(f"{GPUS_TAG} {int(gpus)}")
    if after_job_id:
        if not str(after_job_id).isalnum() or not str(after_job_id).isascii():
            raise ValueError("Invalid predecessor job identifier")
        lines.append(f"{AFTER_TAG} {after_job_id}")
        lines.append(f"{REQUIRE_SUCCESS_TAG} {1 if require_success else 0}")
    lines += [
        f"Set-Location -LiteralPath {ps_quote(job_dir)}",
        _PS_HERE,
        # Start-Process rather than `&` with a `>` redirect, for two reasons.
        # Every path is absolute because this script is started by the runner,
        # so the working directory it inherits is the *runner's*. And `>` in
        # Windows PowerShell 5.1 is Out-File, which writes UTF-16 with a BOM --
        # the job's log would come back in an encoding nothing downstream can
        # read. Start-Process copies the child's bytes through untouched.
        f"$__moleditpy_shell = {_PS_SHELL}",
        "$__moleditpy_p = Start-Process -FilePath $__moleditpy_shell -ArgumentList "
        f"{_PS_ARGS},{_file_argument(ps_quote(_join(script_name)))} "
        "-WorkingDirectory $__moleditpy_dir "
        f"-RedirectStandardOutput (Join-Path $__moleditpy_dir {ps_quote(_join(log_name))}) "
        f"-RedirectStandardError (Join-Path $__moleditpy_dir {ps_quote(_join(log_name + '.err'))}) "
        "-WindowStyle Hidden -Wait -PassThru",
        "$__moleditpy_rc = $__moleditpy_p.ExitCode",
        "if ($null -eq $__moleditpy_rc) { $__moleditpy_rc = 0 }",
        f"Set-Content -LiteralPath {ps_quote(status_path)} -Value $__moleditpy_rc -Encoding ascii",
        "exit $__moleditpy_rc",
        "",
    ]
    return "\r\n".join(lines)


def build_runner_script(directory: str, poll_seconds: int = RUNNER_POLL_SECONDS) -> str:
    """The runner itself, with its own directory baked in."""
    quoted = ps_quote(directory)
    # Outside the f-strings; see enqueue_command.
    running = "('running\\' + $entry)"
    # Fractional allowed: production passes 5, and the tests that drive a real
    # runner would otherwise pay a whole second per dispatch.
    poll = max(0.1, float(poll_seconds))
    return "\r\n".join(
        [
            "# MoleditPy remote job runner. Runs the scripts in queue\\ in name order,",
            "# at most `slots` at a time, and exits as soon as nothing is left to run.",
            f"Set-Location -LiteralPath {quoted}",
            # Set-Location moves PowerShell's *location*; whether Start-Process
            # resolves a relative path against that or against the process's
            # working directory differs between Windows PowerShell 5.1 and
            # pwsh 7. Everything handed to Start-Process is therefore absolute,
            # so neither reading is wrong.
            _PS_HERE,
            # The runner keeps its own log: it is started without redirection
            # (see ensure_runner_command), so nothing else would catch its
            # errors.
            "try { Start-Transcript -LiteralPath "
            f"{ps_quote(_join(directory, RUNNER_LOG_NAME))} -Force | Out-Null }} catch {{ }}",
            f"$__moleditpy_shell = {_PS_SHELL}",
            "",
            "function Get-DirCount($name) {",
            "    return @(Get-ChildItem -LiteralPath $name -File "
            "-ErrorAction SilentlyContinue).Count",
            "}",
            "",
            "function Read-Limit($file, $fallback) {",
            "    # Re-read every pass, so the limits can change without a restart.",
            "    $v = Get-Content -LiteralPath $file -ErrorAction SilentlyContinue | "
            "Select-Object -First 1",
            "    if ($v -match '^\\d+$' -and [int]$v -gt 0) { return [int]$v }",
            "    return $fallback",
            "}",
            "",
            f"function Get-Slots {{ return (Read-Limit {ps_quote(SLOTS_NAME)} 1) }}",
            "",
            "function Get-TotalCores {",
            # Physical cores, not hardware threads: ProcessorCount counts the
            # latter, and a budget of twelve on a six-core machine lets two
            # six-core jobs thrash each other.
            f"    {_PS_CORE_COUNT}",
            "    if ($c -lt 1) { $c = 1 }",
            f"    return (Read-Limit {ps_quote(CORES_NAME)} $c)",
            "}",
            "",
            "function Get-Header($path, $tag) {",
            "    foreach ($line in (Get-Content -LiteralPath $path "
            "-ErrorAction SilentlyContinue)) {",
            "        if ($line.StartsWith($tag)) { return $line.Substring($tag.Length).Trim() }",
            "    }",
            "    return ''",
            "}",
            "",
            *_PS_GPU_FUNCTIONS,
            "",
            "function Get-JobPriority($path) {",
            f"    $override = Join-Path {ps_quote(PRIORITY_DIR)} ([IO.Path]::GetFileName($path))",
            "    if (Test-Path -LiteralPath $override) {",
            "        $v = Get-Content -LiteralPath $override -ErrorAction SilentlyContinue | Select-Object -First 1",
            "    } else {",
            f"        $v = Get-Header $path {ps_quote(PRIORITY_TAG)}",
            "    }",
            f"    if ($v -match '^-?[0-9]{{1,4}}$' -and [int]$v -ge {MIN_PRIORITY} -and [int]$v -le {MAX_PRIORITY}) {{ return [int]$v }}",
            "    return 0",
            "}",
            "",
            "function Get-JobCores($path) {",
            f"    $v = Get-Header $path {ps_quote(CORES_TAG)}",
            "    # 0 is a request for no cores; only a missing or garbled count is one.",
            "    if ($v -match '^\\d+$') { return [int]$v }",
            "    return 1",
            "}",
            "",
            "function Get-UsedCores {",
            "    $total = 0",
            "    foreach ($f in @(Get-ChildItem -LiteralPath 'running' -File "
            "-ErrorAction SilentlyContinue)) {",
            "        $total += (Get-JobCores $f.FullName)",
            "    }",
            "    return $total",
            "}",
            "",
            "function Get-TotalMemory {",
            # Not Read-Limit: an explicit 0 in the file means "do not schedule
            # on memory", and Read-Limit treats 0 as absent and would fall back
            # to the machine's total. The bash flavour honours a written 0, and
            # the two must not disagree about what the same file means.
            f"    $v = Get-Content -LiteralPath {ps_quote(MEMORY_NAME)} "
            "-ErrorAction SilentlyContinue | Select-Object -First 1",
            "    if ($v -match '^\\d+$') { return [int]$v }",
            "    $mb = 0",
            "    try {",
            "        $bytes = (Get-CimInstance -ClassName Win32_ComputerSystem "
            "-ErrorAction Stop).TotalPhysicalMemory",
            "        if ($bytes) { $mb = [int]([math]::Floor($bytes / 1MB)) }",
            "    } catch { $mb = 0 }",
            "    return $mb",
            "}",
            "",
            "# 0 when the job asked for none, which is what a blank field means.",
            "function Get-JobMemory($path) {",
            f"    $v = Get-Header $path {ps_quote(MEMORY_TAG)}",
            "    if ($v -match '^\\d+$') { return [int]$v }",
            "    return 0",
            "}",
            "",
            "function Get-UsedMemory {",
            "    $total = 0",
            "    foreach ($f in @(Get-ChildItem -LiteralPath 'running' -File "
            "-ErrorAction SilentlyContinue)) {",
            "        $total += (Get-JobMemory $f.FullName)",
            "    }",
            "    return $total",
            "}",
            "",
            "# Where a job id currently is, as @(dir, entry). $null if never queued here.",
            "function Find-Entry($jobId) {",
            "    foreach ($d in @('held','queue','running','done')) {",
            "        $m = @(Get-ChildItem -LiteralPath $d -File -ErrorAction SilentlyContinue | "
            "Where-Object { $_.Name -like ('*_' + $jobId + '.*') })",
            "        if ($m.Count -gt 0) { return @($d, $m[0].Name) }",
            "    }",
            "    return $null",
            "}",
            "",
            "function Block-Entry($entry) {",
            "    Move-Item -LiteralPath ('queue\\' + $entry) -Destination ('done\\' + $entry) "
            "-ErrorAction SilentlyContinue",
            f"    Set-Content -LiteralPath ('status\\' + $entry) -Value {ps_quote(STATUS_BLOCKED)} "
            "-Encoding ascii",
            "}",
            "",
            "function Invoke-Reap {",
            "    foreach ($f in @(Get-ChildItem -LiteralPath 'running' -File "
            "-ErrorAction SilentlyContinue)) {",
            "        $entry = $f.Name",
            "        # Not $pid: that is an automatic variable holding this",
            "        # process's own id, and writing to it would make the check below",
            "        # test the runner instead of the job.",
            # Over once it has written its exit code, as in the bash runner,
            # whose zombies made the process check alone lag behind it.
            "        if (-not (Test-Path -LiteralPath ('status\\' + $entry))) {",
            "            $jobPid = Get-Content -LiteralPath ('pids\\' + $entry) "
            "-ErrorAction SilentlyContinue | Select-Object -First 1",
            "            if ($jobPid -match '^\\d+$' -and "
            "(Get-Process -Id ([int]$jobPid) -ErrorAction SilentlyContinue)) { continue }",
            # A forced start swaps its own pid for the job's with Move-Item
            # -Force, which in Windows PowerShell deletes the old file before
            # renaming the new one. A read in between found no pid, and the
            # reaper moved a job that was just starting out from under it: it
            # never ran, and sat in done/ with no exit code. Look once more.
            "            Start-Sleep -Milliseconds 500",
            "            if (Test-Path -LiteralPath ('status\\' + $entry)) { $jobPid = $null }",
            "            else {",
            "                $jobPid = Get-Content -LiteralPath ('pids\\' + $entry) "
            "-ErrorAction SilentlyContinue | Select-Object -First 1",
            "                if ($jobPid -match '^\\d+$' -and "
            "(Get-Process -Id ([int]$jobPid) -ErrorAction SilentlyContinue)) { continue }",
            "            }",
            "        }",
            "        # An empty pid file means the job never started; either way it is",
            "        # over, and leaving it here would hold its cores for ever.",
            "        Move-Item -LiteralPath ('running\\' + $entry) "
            "-Destination ('done\\' + $entry) -ErrorAction SilentlyContinue",
            "        Remove-Item -LiteralPath ('pids\\' + $entry) -Force "
            "-ErrorAction SilentlyContinue",
            f"        Remove-Item -LiteralPath ({ps_quote(GPU_DIR + chr(92))} + $entry) -Force "
            "-ErrorAction SilentlyContinue",
            "    }",
            "}",
            "",
            "# True when everything $entry waits for has happened. A dependency that can",
            "# never be satisfied is moved aside rather than left in the queue: it would",
            "# otherwise keep this runner alive for ever, and a runner that exits when",
            "# the queue empties must have no way to be stuck with an immortal queue.",
            "function Test-Ready($entry) {",
            f"    $after = Get-Header ('queue\\' + $entry) {ps_quote(AFTER_TAG)}",
            "    if (-not $after) { return $true }",
            "    $loc = Find-Entry $after",
            "    if ($null -eq $loc) { Block-Entry $entry; return $false }",
            "    if ($loc[0] -ne 'done') { return $false }",
            "    if (Test-Path -LiteralPath ('after_any\\' + $entry)) { return $true }",
            f"    $need = Get-Header ('queue\\' + $entry) {ps_quote(REQUIRE_SUCCESS_TAG)}",
            "    if ($need -ne '1') { return $true }",
            "    $rc = Get-Content -LiteralPath ('status\\' + $loc[1]) "
            "-ErrorAction SilentlyContinue | Select-Object -First 1",
            "    if ($rc -eq '0') { return $true }",
            "    Block-Entry $entry",
            "    return $false",
            "}",
            "",
            "function Start-Entry($entry, $devs) {",
            "    # Claiming a job *is* moving it: Move-Item fails when the",
            "    # destination exists, so two runners cannot both win.",
            "    try {",
            "        Move-Item -LiteralPath ('queue\\' + $entry) "
            "-Destination ('running\\' + $entry) -ErrorAction Stop",
            "    } catch { return }",
            # Recorded before the start, so the next pick in this pass sees
            # them taken. Only for a job that asked: an empty
            # CUDA_VISIBLE_DEVICES hides every GPU. The runner's own value is
            # put back for the jobs after it.
            "    $savedDevices = $env:CUDA_VISIBLE_DEVICES",
            "    if ($devs) {",
            f"        [IO.Directory]::CreateDirectory((Join-Path $__moleditpy_dir {ps_quote(GPU_DIR)})) | Out-Null",
            f"        Set-Content -LiteralPath ({ps_quote(GPU_DIR + chr(92))} + $entry) -Value $devs -Encoding ascii",
            "        $env:CUDA_VISIBLE_DEVICES = $devs",
            "    }",
            "    try {",
            "    $proc = Start-Process -FilePath $__moleditpy_shell -ArgumentList "
            f"{_PS_ARGS},{_file_argument(running)} "
            "-WorkingDirectory $__moleditpy_dir -WindowStyle Hidden -PassThru",
            "    } finally { if ($devs) { $env:CUDA_VISIBLE_DEVICES = $savedDevices } }",
            # Written then moved, as in the bash runner: Set-Content creates
            # the file before it writes the id, and a cancel reading it then
            # found nothing to kill and reported success.
            "    Set-Content -LiteralPath ('tmp\\' + $entry + '.pid') -Value $proc.Id -Encoding ascii",
            "    Move-Item -LiteralPath ('tmp\\' + $entry + '.pid') "
            "-Destination ('pids\\' + $entry) -Force",
            "}",
            "",
            "function Invoke-Forced {",
            f"    foreach ($f in @(Get-ChildItem -LiteralPath {ps_quote(FORCED_DIR)} -File -ErrorAction SilentlyContinue)) {{",
            "        $entry = $f.Name",
            "        if (Test-Path -LiteralPath ('queue\\' + $entry)) {",
            "            if (-not (Test-Ready $entry)) { continue }",
            "            $devs = ''",
            "            $wantgpu = Get-JobGpus ('queue\\' + $entry)",
            "            if ($wantgpu -gt 0) {",
            "                $gpucap = Get-TotalGpus",
            "                if ($wantgpu -gt $gpucap) { $wantgpu = $gpucap }",
            "                if ($wantgpu -gt 0) { $devs = Select-Gpus $wantgpu $gpucap 1 }",
            "            }",
            "            Start-Entry $entry $devs",
            "        } elseif ((Test-Path -LiteralPath ('tmp\\' + $entry)) -or (Test-Path -LiteralPath ('held\\' + $entry))) { continue }",
            "        Remove-Item -LiteralPath $f.FullName -Force -ErrorAction SilentlyContinue",
            "    }",
            "}",
            "",
            "function Invoke-Dispatch {",
            "    Invoke-Forced",
            "    # Pausing stops new work only. Killing what is already running would",
            "    # make 'pause' mean 'throw away the last six hours'.",
            f"    if (Test-Path -LiteralPath {ps_quote(PAUSED_NAME)}) {{ return }}",
            # Only once a job could start, as in the bash runner: each is a CIM
            # query, and most passes start nothing.
            "    if ((Get-DirCount 'running') -ge (Get-Slots)) { return }",
            "    $cap = $null",
            "    $memcap = $null",
            "    $gpucap = $null",
            # Sorted on the number itself, not as text: past 9999 the padding
            # runs out and job_10000 sorts before job_9999, inverting the
            # dispatch order exactly when a queue has been busy a long time.
            "    foreach ($f in @(Get-ChildItem -LiteralPath 'queue' -File "
            "-ErrorAction SilentlyContinue | "
            "Sort-Object @{Expression={Get-JobPriority $_.FullName};Descending=$true}, "
            "@{Expression={[long](($_.Name -split '_')[1])}}, Name)) {",
            "        if ((Get-DirCount 'running') -ge (Get-Slots)) { break }",
            "        $entry = $f.Name",
            "        if (-not (Test-Ready $entry)) { continue }",
            "        if ($null -eq $cap) {",
            "            $cap = Get-TotalCores",
            "            $memcap = Get-TotalMemory",
            "        }",
            "        $want = Get-JobCores ('queue\\' + $entry)",
            "        # A job asking for more than the machine has would otherwise wait",
            "        # for ever; give it everything, so it runs on its own.",
            "        if ($want -gt $cap) { $want = $cap }",
            "        if (((Get-UsedCores) + $want) -gt $cap) {",
            "            # Strict FIFO: wait for room rather than letting small jobs",
            "            # jump the queue, which would starve anything large.",
            "            break",
            "        }",
            "        $wantmem = Get-JobMemory ('queue\\' + $entry)",
            "        if ($memcap -gt 0 -and $wantmem -gt $memcap) { $wantmem = $memcap }",
            "        # Memory is a second budget, for the same reason: two jobs of",
            "        # 90G on a 120G machine must not both start because the cores",
            "        # were free. Overcommitting memory kills a job hours in.",
            "        if ($memcap -gt 0 -and ((Get-UsedMemory) + $wantmem) -gt $memcap) {",
            "            break",
            "        }",
            "        # GPUs are the third budget, held by device rather than by sum.",
            "        # nvidia-smi is asked only once a job wants one.",
            "        $devs = ''",
            "        $wantgpu = Get-JobGpus ('queue\\' + $entry)",
            "        if ($wantgpu -gt 0) {",
            "            if ($null -eq $gpucap) { $gpucap = Get-TotalGpus }",
            "            if ($wantgpu -gt $gpucap) { $wantgpu = $gpucap }",
            "            if ($wantgpu -gt 0) {",
            "                $devs = Select-Gpus $wantgpu $gpucap 0",
            "                if ($null -eq $devs) { break }",
            "            }",
            "        }",
            "        Start-Entry $entry $devs",
            "    }",
            "}",
            "",
            "while ($true) {",
            "    Invoke-Reap",
            "    Invoke-Dispatch",
            "    if ((Get-DirCount 'running') -eq 0 -and (Get-DirCount 'queue') -eq 0) {",
            "        Remove-Item -LiteralPath 'lock' -Recurse -Force -ErrorAction SilentlyContinue",
            "        # Look again now the lock is gone. A job enqueued between the test",
            "        # above and the release would otherwise sit in the queue for ever:",
            "        # whoever put it there saw a live runner, and so did not start one.",
            "        if ((Get-DirCount 'queue') -eq 0) { exit 0 }",
            "        # Something arrived. Take the lock back, unless a new runner beat",
            "        # us to it -- in which case that one will dispatch it.",
            "        try { New-Item -ItemType Directory -Path 'lock' -ErrorAction Stop "
            "| Out-Null } catch { exit 0 }",
            "        Set-Content -LiteralPath 'lock\\pid' -Value $PID -Encoding ascii",
            "        Set-Content -LiteralPath 'lock\\features' -Value holds1 -Encoding ascii",
            "        continue",
            "    }",
            f"    Start-Sleep -Seconds {poll:g}",
            "}",
            "",
        ]
    )


def prepare_command(directory: str) -> str:
    """Create the runner's directories. Safe to repeat."""
    quoted = ps_quote(directory)
    names = ",".join(ps_quote(name) for name in SUBDIRS)
    return (
        f"New-Item -ItemType Directory -Force -Path {quoted} | Out-Null; "
        f"Set-Location -LiteralPath {quoted}; "
        f"foreach ($d in @({names})) {{ "
        "New-Item -ItemType Directory -Force -Path $d | Out-Null }"
    )


def claim_sequence_command(directory: str) -> str:
    """Take the next dispatch number, and print it. Never goes backwards.

    Same rule as the bash flavour: the highest ever issued is kept on the host,
    because deriving the number from the queue alone restarts it when a user
    clears ``done/`` -- and a new job then sorts ahead of everything waiting.
    """
    quoted = ps_quote(directory)
    counter = ps_quote(_join(directory, SEQUENCE_NAME))
    temp = ps_quote(_join(directory, SEQUENCE_NAME + ".tmp"))
    return (
        f"Set-Location -LiteralPath {quoted}; "
        f"$v = Get-Content -LiteralPath {counter} -ErrorAction SilentlyContinue | "
        "Select-Object -First 1; "
        r"$n = 0; if ($v -match '^\d+$') { $n = [int]$v }; "
        "foreach ($d in @('held','queue','running','done')) { "
        "foreach ($f in @(Get-ChildItem -LiteralPath $d -File "
        "-ErrorAction SilentlyContinue)) { "
        "$m = ($f.Name -split '_')[1]; "
        r"if ($m -match '^\d+$' -and [int]$m -gt $n) { $n = [int]$m } } }; "
        "$n = $n + 1; "
        f"Set-Content -LiteralPath {temp} -Value $n -Encoding ascii; "
        f"Move-Item -LiteralPath {temp} -Destination {counter} -Force; "
        "$n"
    )


def runner_script_name(version: str) -> str:
    """The runner script's file name for one version of the plugin.

    Named after the version for the same reasons as the bash flavour: a
    runner that is up holds its script open, and a script that ran a job is
    worth keeping, at least until the next submission.
    """
    return f"moleditpy_runner_v{version}.ps1"


def setup_command(
    directory: str, slots: int, cores: int, memory_mb: int = 0, gpus: Optional[int] = None
) -> str:
    """Prepare, set the limits, and report the runner script already there."""
    version_path = ps_quote(_join(directory, VERSION_NAME))
    prefix = ps_quote(_join(directory, "moleditpy_runner_v"))
    parts = [
        prepare_command(directory),
        set_slots_command(directory, slots),
        set_cores_command(directory, cores),
        set_memory_command(directory, memory_mb),
        set_gpus_command(directory, gpus),
        # Reported only when the script that version names is really still
        # there: a version whose file has been deleted would have the caller
        # skip the upload and then start a runner that does not exist.
        f"$v = if (Test-Path -LiteralPath {version_path}) "
        f"{{ Get-Content -LiteralPath {version_path} | Select-Object -First 1 }} else {{ '' }}",
        f"if ($v -and (Test-Path -LiteralPath ({prefix} + $v + '.ps1'))) {{ $v }}",
    ]
    return "; ".join(parts)


def store_version_command(directory: str, version: str) -> str:
    """Record which runner script is on the host, after uploading it."""
    path = ps_quote(_join(directory, VERSION_NAME))
    return f"Set-Content -LiteralPath {path} -Value {ps_quote(version)} -Encoding ascii"


def list_command(directory: str) -> str:
    """Every entry the runner knows about, as ``<state> <entry>`` lines."""
    quoted = ps_quote(directory)
    return (
        f"if (-not (Test-Path -LiteralPath {quoted})) {{ exit 0 }}; "
        f"Set-Location -LiteralPath {quoted}; "
        "foreach ($d in @('held','queue','running','done')) { "
        "foreach ($f in @(Get-ChildItem -LiteralPath $d -File "
        '-ErrorAction SilentlyContinue)) { "$d $($f.Name)" } }'
    )


def enqueue_command(directory: str, entry: str, *, force: bool = False) -> str:
    """Move an uploaded script from ``tmp`` into ``queue``."""
    # Built before the f-strings, not inside them: a backslash in an f-string
    # *expression* is a syntax error before Python 3.12, and this plugin
    # supports 3.9 upwards -- so the module would not even import for most of
    # its users, which is exactly how CI found this.
    entry = require_entry(entry)
    source = ps_quote(_join("tmp", entry))
    target = ps_quote(_join("queue", entry))
    marker = (
        f"New-Item -ItemType File -Path {ps_quote(_join(FORCED_DIR, entry))} -Force -ErrorAction Stop | Out-Null; "
        if force
        else ""
    )
    return (
        f"Set-Location -LiteralPath {ps_quote(directory)}; "
        f"{marker}Move-Item -LiteralPath {source} -Destination {target} -Force"
    )


def ensure_runner_command(directory: str, script_name: str) -> str:
    """One command that guarantees a runner is up, and is safe to repeat.

    Run *after* the job is in the queue, never before: a runner started first
    can empty the queue and exit before the job arrives.
    """
    quoted = ps_quote(directory)
    return (
        f"Set-Location -LiteralPath {quoted}; "
        # The script has to be there, or "started" would be a lie and the queue
        # would simply never move.
        f"if (-not (Test-Path -LiteralPath {ps_quote(script_name)})) "
        "{ 'missing'; exit 1 }; "
        # Reclaim a lock left behind by a runner that is no longer alive. One
        # with no pid yet is a runner still being started, as in the bash
        # flavour, until it has been so for longer than starting one takes.
        "if (Test-Path -LiteralPath 'lock') { "
        "$p = Get-Content -LiteralPath 'lock\\pid' -ErrorAction SilentlyContinue | "
        "Select-Object -First 1; "
        "if ($p -match '^\\d+$') { $stale = -not (Get-Process -Id ([int]$p) "
        "-ErrorAction SilentlyContinue) } else { $stale = ((Get-Date) - "
        "(Get-Item -LiteralPath 'lock' -Force).LastWriteTime).TotalMinutes -gt "
        f"{LOCK_START_GRACE_MINUTES} }}; "
        "if ($stale) { "
        "Remove-Item -LiteralPath 'lock' -Recurse -Force -ErrorAction SilentlyContinue } }; "
        "try { New-Item -ItemType Directory -Path 'lock' -ErrorAction Stop | Out-Null } "
        "catch { 'running'; exit 0 }; "
        # Absolute, and with an explicit working directory: Start-Process
        # resolves relative paths against PowerShell's location in pwsh 7 and
        # against the process's working directory in 5.1.
        f"$__moleditpy_shell = {_PS_SHELL}; {_PS_HERE}; "
        f"$proc = Start-Process -FilePath $__moleditpy_shell -ArgumentList {_PS_ARGS},"
        f"{_file_argument(ps_quote(script_name))} "
        # No -Redirect*: with one, Start-Process creates the child inheriting
        # every inheritable handle of this process -- the pipe the plugin reads
        # this command's output through among them. The command then did not
        # return until the runner exited, which is when the whole queue had
        # drained: a submission behind an hour-long job waited the hour. The
        # runner writes its own log instead (Start-Transcript).
        "-WorkingDirectory $__moleditpy_dir -WindowStyle Hidden -PassThru; "
        "Set-Content -LiteralPath 'lock\\pid' -Value $proc.Id -Encoding ascii; "
        "Set-Content -LiteralPath 'lock\\features' -Value holds1 -Encoding ascii; "
        "'started'"
    )


def cancel_command(directory: str, entry: str) -> str:
    """Cancel whether the job is waiting or already running."""
    entry = require_entry(entry)
    quoted = ps_quote(directory)
    # Outside the f-strings; see enqueue_command.
    queued = ps_quote(_join("queue", entry))
    finished = ps_quote(_join("done", entry))
    pid_file = ps_quote(_join("pids", entry))
    return (
        f"Set-Location -LiteralPath {quoted}; "
        f"try {{ Move-Item -LiteralPath {ps_quote(_join('held', entry))} -Destination {finished} -ErrorAction Stop; 'dequeued'; exit 0 }} catch {{ }}; "
        f"try {{ Move-Item -LiteralPath {queued} "
        f"-Destination {finished} -ErrorAction Stop; 'dequeued'; exit 0 }} "
        "catch { }; "
        f"$p = Get-Content -LiteralPath {pid_file} "
        "-ErrorAction SilentlyContinue | Select-Object -First 1; "
        "if (-not ($p -match '^\\d+$')) { exit 0 }; "
        # /T for the tree: the queued script is a PowerShell host that started
        # the wrapper as a child, which started the payload as its own.
        "& taskkill /PID $p /T /F"
    )


def release_command(directory: str, entry: str) -> str:
    """The PowerShell half of :func:`remote_runner.release_command`.

    The header is rewritten only for a live helper older than the marker, and
    then as UTF-8 with a BOM, which Windows PowerShell 5.1 reads back intact;
    ASCII turned a non-ASCII job directory into question marks.
    """
    entry = require_entry(entry)
    quoted = ps_quote(directory)
    held = ps_quote(_join("held", entry))
    queued = ps_quote(_join("queue", entry))
    tag = ps_quote(REQUIRE_SUCCESS_TAG)
    return (
        f"Set-Location -LiteralPath {quoted}; "
        f"if (-not ((Test-Path -LiteralPath {held}) -or (Test-Path -LiteralPath {queued}))) {{ exit 0 }}; "
        "[IO.Directory]::CreateDirectory((Join-Path (Get-Location).Path 'after_any')) | Out-Null; "
        f"[IO.File]::WriteAllText((Join-Path (Get-Location).Path {ps_quote(_join('after_any', entry))}), '1'); "
        "$helperPid = Get-Content -LiteralPath 'lock\\pid' -ErrorAction SilentlyContinue | Select-Object -First 1; "
        "$features = Get-Content -LiteralPath 'lock\\features' -ErrorAction SilentlyContinue | Select-Object -First 1; "
        f"if ((Test-Path -LiteralPath {queued}) -and $helperPid -match '^\\d+$' -and "
        "(Get-Process -Id ([int]$helperPid) -ErrorAction SilentlyContinue) -and $features -ne 'holds1') { "
        f"$lines = Get-Content -LiteralPath {queued}; "
        f"$lines = $lines | ForEach-Object {{ if ($_ -like ({tag} + '*')) "
        f"{{ {tag} + ' 0' }} else {{ $_ }} }}; "
        f"Set-Content -LiteralPath {queued} -Value $lines -Encoding UTF8 }}; "
        "'released'"
    )


def force_command(directory: str, entry: str) -> str:
    """The PowerShell half of :func:`remote_runner.force_command`.

    Same order, for the same reason: the pid file is created first, holding
    this process's own id, so the reaper never sees the claimed entry without
    a live pid. New-Item without -Force fails on an existing file, which is the
    exclusive create ``set -C`` gives the bash flavour.
    """
    entry = require_entry(entry)
    quoted = ps_quote(directory)
    queued = ps_quote(_join("queue", entry))
    running = _join("running", entry)
    finished = ps_quote(_join("done", entry))
    pid_file = ps_quote(_join("pids", entry))
    temp = ps_quote(_join("tmp", entry + ".pid"))
    return (
        f"Set-Location -LiteralPath {quoted}; "
        f"if (-not (Test-Path -LiteralPath {queued})) {{ '{NOT_QUEUED}'; exit 0 }}; "
        f"try {{ New-Item -ItemType File -Path {pid_file} -Value $PID -ErrorAction Stop "
        f"| Out-Null }} catch {{ '{NOT_QUEUED}'; exit 0 }}; "
        f"try {{ Move-Item -LiteralPath {queued} -Destination {ps_quote(running)} "
        "-ErrorAction Stop } catch { "
        f"if (Test-Path -LiteralPath {finished}) {{ Remove-Item -LiteralPath {pid_file} "
        f"-Force -ErrorAction SilentlyContinue }}; '{NOT_QUEUED}'; exit 0 }}; "
        # Free GPUs first and busy ones past that, as the helper's forced
        # dispatch does. This process only starts the job, so the variable
        # needs no restoring.
        + "; ".join(_PS_GPU_FUNCTIONS)
        + f"; $w = Get-JobGpus {ps_quote(running)}; $d = ''; "
        "if ($w -gt 0) { $t = Get-TotalGpus; if ($w -gt $t) { $w = $t }; "
        "if ($w -gt 0) { $d = Select-Gpus $w $t 1 } }; "
        f"if ($d) {{ New-Item -ItemType Directory -Force -Path {ps_quote(GPU_DIR)} | Out-Null; "
        f"Set-Content -LiteralPath {ps_quote(_join(GPU_DIR, entry))} -Value $d -Encoding ascii; "
        "$env:CUDA_VISIBLE_DEVICES = $d }; "
        f"$__moleditpy_shell = {_PS_SHELL}; {_PS_HERE}; "
        f"$proc = Start-Process -FilePath $__moleditpy_shell -ArgumentList {_PS_ARGS},"
        f"{_file_argument(ps_quote(running))} "
        # Not redirected, for the reason given in ensure_runner_command.
        "-WorkingDirectory $__moleditpy_dir -WindowStyle Hidden -PassThru; "
        f"Set-Content -LiteralPath {temp} -Value $proc.Id -Encoding ascii; "
        f"Move-Item -LiteralPath {temp} -Destination {pid_file} -Force; "
        f"'{FORCED}'"
    )


def queue_detail_command(directory: str) -> str:
    """The PowerShell half of :func:`remote_runner.queue_detail_command`.

    The same lines, so :func:`remote_runner.parse_queue_detail` reads both.
    """
    quoted = ps_quote(directory)
    limits = ",".join(ps_quote(name) for name in (SLOTS_NAME, CORES_NAME, MEMORY_NAME, GPUS_NAME))
    cores_tag = ps_quote(CORES_TAG)
    memory_tag = ps_quote(MEMORY_TAG)
    priority_tag = ps_quote(PRIORITY_TAG)
    gpus_tag = ps_quote(GPUS_TAG)
    return (
        f"if (-not (Test-Path -LiteralPath {quoted})) {{ exit 0 }}; "
        f"Set-Location -LiteralPath {quoted}; "
        f"if (Test-Path -LiteralPath {ps_quote(PAUSED_NAME)}) {{ 'paused 1' }}; "
        f"foreach ($n in @({limits})) {{ "
        "$v = Get-Content -LiteralPath $n -ErrorAction SilentlyContinue | Select-Object -First 1; "
        'if ($v) { "limit $n $v" } }; '
        "foreach ($d in @('running','held','queue')) { "
        "foreach ($f in @(Get-ChildItem -LiteralPath $d -File -ErrorAction SilentlyContinue)) { "
        "$c = 1; $m = 0; $p = 0; $g = 0; "
        "foreach ($line in (Get-Content -LiteralPath $f.FullName -ErrorAction SilentlyContinue)) { "
        f"if ($line.StartsWith({cores_tag})) {{ $v = $line.Substring({len(CORES_TAG)}).Trim(); "
        r"if ($v -match '^\d+$') { $c = [int]$v } }; "
        f"if ($line.StartsWith({memory_tag})) {{ $v = $line.Substring({len(MEMORY_TAG)}).Trim(); "
        r"if ($v -match '^\d+$') { $m = [int]$v } }; "
        f"if ($line.StartsWith({gpus_tag})) {{ $v = $line.Substring({len(GPUS_TAG)}).Trim(); "
        r"if ($v -match '^\d+$') { $g = [int]$v } }; "
        f"if ($line.StartsWith({priority_tag})) {{ $p = $line.Substring({len(PRIORITY_TAG)}).Trim() }} }}; "
        f"$override = Join-Path {ps_quote(PRIORITY_DIR)} $f.Name; "
        "if (Test-Path -LiteralPath $override) { $p = Get-Content -LiteralPath $override | Select-Object -First 1 }; "
        f"if ($p -notmatch '^-?[0-9]{{1,4}}$' -or [int]$p -lt {MIN_PRIORITY} -or [int]$p -gt {MAX_PRIORITY}) {{ $p = 0 }}; "
        f"$x = Get-Content -LiteralPath (Join-Path {ps_quote(GPU_DIR)} $f.Name) "
        "-ErrorAction SilentlyContinue | Select-Object -First 1; "
        '"entry $d $($f.Name) $c $m $p $g $x".TrimEnd() } }'
    )


def set_hold_command(directory: str, entry: str, held: bool) -> str:
    """The same atomic queue/held claim as the Bash helper."""
    entry = require_entry(entry)
    source, target = ("queue", "held") if held else ("held", "queue")
    compatible = (
        (
            "$helperPid = Get-Content -LiteralPath 'lock\\pid' -ErrorAction SilentlyContinue | Select-Object -First 1; "
            "$features = Get-Content -LiteralPath 'lock\\features' -ErrorAction SilentlyContinue | Select-Object -First 1; "
            "if ($helperPid -match '^\\d+$' -and (Get-Process -Id $helperPid -ErrorAction SilentlyContinue) -and $features -ne 'holds1') "
            "{ throw 'An older helper is running; let its queue finish before holding jobs.' }; "
        )
        if held
        else ""
    )
    return (
        "$ErrorActionPreference = 'Stop'; "
        f"Set-Location -LiteralPath {ps_quote(directory)}; "
        + compatible
        + "[IO.Directory]::CreateDirectory((Join-Path (Get-Location).Path 'held')) | Out-Null; "
        f"$sourceFile = {ps_quote(_join(source, entry))}; $targetFile = {ps_quote(_join(target, entry))}; "
        "try { [IO.File]::Move((Join-Path (Get-Location).Path $sourceFile), (Join-Path (Get-Location).Path $targetFile)); 'updated' } "
        f"catch [IO.IOException] {{ if (Test-Path -LiteralPath $targetFile) {{ 'updated' }} else {{ '{NOT_QUEUED}' }} }}"
    )


def set_priority_command(directory: str, entry: str, priority: int) -> str:
    """Same waiting-only priority override as the Bash runner."""
    entry = require_entry(entry)
    priority = validate_priority(priority)
    return (
        "$ErrorActionPreference = 'Stop'; "
        f"Set-Location -LiteralPath {ps_quote(directory)} -ErrorAction Stop; "
        f"if (-not ((Test-Path -LiteralPath {ps_quote(_join('queue', entry))}) -or (Test-Path -LiteralPath {ps_quote(_join('held', entry))}))) {{ '{NOT_QUEUED}'; exit 0 }}; "
        f"$priorityRoot = Join-Path (Get-Location).Path {ps_quote(PRIORITY_DIR)}; "
        "[IO.Directory]::CreateDirectory($priorityRoot) | Out-Null; "
        f"$priorityTarget = Join-Path $priorityRoot {ps_quote(entry)}; "
        "$priorityTemp = Join-Path (Join-Path (Get-Location).Path 'tmp') ([guid]::NewGuid().ToString() + '.priority'); "
        f"[IO.File]::WriteAllText($priorityTemp, '{priority}', [Text.Encoding]::ASCII); "
        "try { [IO.File]::Move($priorityTemp, $priorityTarget) } "
        "catch [IO.IOException] { [IO.File]::Replace($priorityTemp, $priorityTarget, [NullString]::Value) }; "
        f"if ((Test-Path -LiteralPath {ps_quote(_join('queue', entry))}) -or (Test-Path -LiteralPath {ps_quote(_join('held', entry))})) {{ 'updated' }} else {{ '{NOT_QUEUED}' }}"
    )


def set_slots_command(directory: str, slots: int) -> str:
    """Change the job limit under a running runner; it re-reads it each pass."""
    path = ps_quote(_join(directory, SLOTS_NAME))
    return f"Set-Content -LiteralPath {path} -Value {max(1, int(slots))} -Encoding ascii"


#: Physical cores, falling back to logical processors. ProcessorCount counts
#: hardware threads, so on a hyperthreaded machine it is double the number of
#: cores a calculation can actually use.
_PS_CORE_COUNT = (
    "$t = [Environment]::ProcessorCount; $c = 0; "
    "try { $c = [int]((Get-CimInstance -ClassName Win32_Processor -ErrorAction Stop "
    "| Measure-Object -Property NumberOfCores -Sum).Sum) } catch { $c = 0 }; "
    "if ($c -lt 1) { $c = $t }"
)


def probe_command() -> str:
    """The host's cores, threads and total memory, spelled as bash spells it."""
    return (
        f"{_PS_CORE_COUNT}; $m = 0; "
        "try { $b = (Get-CimInstance -ClassName Win32_ComputerSystem "
        "-ErrorAction Stop).TotalPhysicalMemory; "
        "if ($b) { $m = [int]([math]::Floor($b / 1MB)) } } catch { $m = 0 }; "
        # Counted as the helper counts them, so the two cannot disagree.
        + _PS_GPU_FUNCTIONS[0]
        + "; Push-Location -LiteralPath $env:TEMP; $g = Get-TotalGpus; Pop-Location; "
        '"cores=$c threads=$t memory=$m gpus=$g"'
    )


def set_memory_command(directory: str, memory_mb: int) -> str:
    """Change the memory budget, in MB. 0 restores the machine's own total."""
    path = ps_quote(_join(directory, MEMORY_NAME))
    value = max(0, int(memory_mb or 0))
    if not value:
        return f"Remove-Item -LiteralPath {path} -Force -ErrorAction SilentlyContinue"
    return f"Set-Content -LiteralPath {path} -Value {value} -Encoding ascii"


def set_gpus_command(directory: str, gpus: Optional[int]) -> str:
    """The PowerShell half of :func:`remote_runner.set_gpus_command`."""
    path = ps_quote(_join(directory, GPUS_NAME))
    if gpus is None:
        return f"Remove-Item -LiteralPath {path} -Force -ErrorAction SilentlyContinue"
    return f"Set-Content -LiteralPath {path} -Value {max(0, int(gpus))} -Encoding ascii"


def set_cores_command(directory: str, cores: int) -> str:
    """Change how many cores the runner may hand out. 0 restores the default."""
    path = ps_quote(_join(directory, CORES_NAME))
    value = max(0, int(cores))
    if not value:
        return f"Remove-Item -LiteralPath {path} -Force -ErrorAction SilentlyContinue"
    return f"Set-Content -LiteralPath {path} -Value {value} -Encoding ascii"


def pause_command(directory: str, paused: bool) -> str:
    """Hold the queue, or let it move again. Running jobs are untouched."""
    path = ps_quote(_join(directory, PAUSED_NAME))
    if paused:
        return f"New-Item -ItemType File -Force -Path {path} | Out-Null"
    return f"Remove-Item -LiteralPath {path} -Force -ErrorAction SilentlyContinue"


def is_paused_command(directory: str) -> str:
    """Prints ``paused`` or ``running``. Same two words as the bash flavour."""
    path = ps_quote(_join(directory, PAUSED_NAME))
    return f"if (Test-Path -LiteralPath {path}) {{ 'paused' }} else {{ 'running' }}"


__all__: List[str] = [
    "ENTRY_SUFFIX",
    "RUNNER_SCRIPT_NAME",
    "build_job_script",
    "build_runner_script",
    "cancel_command",
    "enqueue_command",
    "ensure_runner_command",
    "force_command",
    "is_paused_command",
    "list_command",
    "pause_command",
    "prepare_command",
    "queue_detail_command",
    "release_command",
    "set_cores_command",
    "set_gpus_command",
    "set_memory_command",
    "set_slots_command",
    "setup_command",
    "store_version_command",
]
