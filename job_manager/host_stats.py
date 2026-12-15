"""What a host is doing right now: load, memory, and how many cores it has.

One command, printing ``key=value`` lines, so the parser never has to care
which of the three shapes the host answered in. Nothing here raises for a
missing field: a machine that does not answer about its memory is common
(macOS has no /proc), and it must not cost the reading of its load.

Deliberately cheap, and deliberately not part of polling: this runs only while
the host panel is open, because a load average is worth one command every few
seconds when someone is watching and worth nothing at all when nobody is.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Optional

from .remote_runner import CORE_COUNT_SH

#: One line per NVIDIA GPU: index, utilization %, memory used and total (MB).
GPU_QUERY = (
    "--query-gpu=index,utilization.gpu,memory.used,memory.total --format=csv,noheader,nounits"
)

#: The two /proc/stat sums (busy, total), printed with %.0f -- never a bare
#: print. The cpu line counts jiffies on every logical CPU since boot, so on a
#: 16-thread host the total passes 2^31 after about 15 days up, and mawk 1.3.4
#: 20200120 (Ubuntu 22.04's awk) prints a number that size as 2.15972e+09.
#: bash's $(( )) cannot read that: the whole probe stopped at a syntax error
#: right after the core count, and the host's card showed neither load nor
#: memory. %.0f is exact for every integer a double holds, in every awk.
CPU_SUMS_AWK = "'/^cpu /{printf \"%.0f %.0f\\n\", $2+$3+$4+$7+$8+$9, $2+$3+$4+$5+$6+$7+$8+$9}'"

#: POSIX. /proc first because it is exact, then the portable fallbacks: uptime
#: prints a load average on every Unix, and sysctl answers on macOS and BSD.
#: Each is guarded so a missing source prints nothing rather than an error.
POSIX_COMMAND = (
    # Physical cores are still counted -- the runner queue budgets on them,
    # since `nproc` reporting a six-core machine as twelve would let it
    # overcommit real cores by two -- but the CPU meter itself is thread
    # usability: /proc/stat already aggregates every logical CPU into one
    # 0..1 busy fraction, so it is scaled by $t (threads), not $c, and read
    # back against $t below. Scaling by the wrong one would cap the meter
    # below 100% on any host with hyperthreading, since the fraction can
    # never exceed 1.0 times whatever it was multiplied by.
    f"{CORE_COUNT_SH}; echo cores=$c; "
    "t=$(nproc 2>/dev/null || getconf _NPROCESSORS_ONLN 2>/dev/null || echo 0); echo threads=$t; "
    'inst=""; '
    "if [ -r /proc/stat ]; then "
    "t1=$(awk " + CPU_SUMS_AWK + " /proc/stat 2>/dev/null); "
    "sleep 0.05 2>/dev/null || true; "
    "t2=$(awk " + CPU_SUMS_AWK + " /proc/stat 2>/dev/null); "
    "u1=${t1%% *}; tt1=${t1##* }; "
    "u2=${t2%% *}; tt2=${t2##* }; "
    "du=$((u2 - u1)); dt=$((tt2 - tt1)); "
    'if [ "$dt" -gt 0 ] 2>/dev/null && [ "$t" -gt 0 ] 2>/dev/null; then '
    'inst=$(awk -v du="$du" -v dt="$dt" -v t="$t" \'BEGIN {printf "%.2f", (du/dt)*t}\' 2>/dev/null); '
    "fi; "
    "fi; "
    # Two readings, reported separately rather than spliced into one triple.
    # `load` is the instantaneous CPU busy fraction scaled to threads, which is
    # what the meter draws; `loadavg` is the kernel's own 1/5/15 minute
    # run-queue averages, which is what the three numbers under the target say.
    # Putting the instant reading in the 1-minute slot -- as this did -- made
    # the first of the three a number that was never a load average at all.
    "if [ -r /proc/loadavg ]; then "
    "echo loadavg=$(cut -d' ' -f1-3 /proc/loadavg); "
    "else "
    "echo loadavg=$(LC_ALL=C uptime 2>/dev/null | sed -n 's/.*load averages*:[ ]*//p' | tr -d ','); "
    "fi; "
    'if [ -n "$inst" ]; then echo load=$inst; fi; '
    # MemAvailable is the honest number -- it counts reclaimable cache, which
    # MemFree does not -- but it is not everywhere: the kernel gained it in
    # 3.14, and Git Bash's emulated /proc/meminfo on Windows offers MemTotal
    # and MemFree only. Reading MemAvailable alone left mem_free unset on both,
    # and a host that reports a total with no free is drawn as an empty memory
    # bar with "15.6 GB total" beside it. Collected in one pass and decided at
    # the end so the better answer still wins wherever it exists.
    "if [ -r /proc/meminfo ]; then "
    "awk '/^MemTotal:/{t=$2} /^MemAvailable:/{a=$2} /^MemFree:/{f=$2} "
    'END{if (t) printf "mem_total=%d\\n", int(t/1024); '
    'if (a) printf "mem_free=%d\\n", int(a/1024); '
    'else if (f) printf "mem_free=%d\\n", int(f/1024)}\' /proc/meminfo; '
    "elif command -v sysctl >/dev/null 2>&1; then "
    "echo mem_total=$(( $(sysctl -n hw.memsize 2>/dev/null || echo 0) / 1048576 )); "
    "fi; "
    # NVIDIA only. WSL keeps nvidia-smi outside PATH in a non-login shell.
    "smi=$(command -v nvidia-smi 2>/dev/null || ls /usr/lib/wsl/lib/nvidia-smi 2>/dev/null); "
    'if [ -n "$smi" ]; then "$smi" ' + GPU_QUERY + " 2>/dev/null | sed 's/ //g; s/^/gpu=/'; fi; "
    "true"
)

#: PowerShell, for the native Windows host. TotalVisibleMemorySize and
#: FreePhysicalMemory are in KB; LoadPercentage is a percentage, which is not a
#: load average -- it is scaled to the logical processor (thread) count, to
#: match the POSIX side reading thread usability rather than physical cores.
POWERSHELL_COMMAND = (
    "$os = Get-CimInstance Win32_OperatingSystem; "
    "$cpu = Get-CimInstance Win32_Processor | Measure-Object -Property LoadPercentage "
    "-Average; "
    "$cores = (Get-CimInstance Win32_Processor | "
    "Measure-Object -Property NumberOfCores -Sum).Sum; "
    "$threads = (Get-CimInstance Win32_Processor | "
    "Measure-Object -Property NumberOfLogicalProcessors -Sum).Sum; "
    'Write-Output "cores=$cores"; '
    'Write-Output "threads=$threads"; '
    'Write-Output "mem_total=$([int]($os.TotalVisibleMemorySize/1024))"; '
    'Write-Output "mem_free=$([int]($os.FreePhysicalMemory/1024))"; '
    'Write-Output "load=$([math]::Round($cpu.Average * $threads / 100, 2))"; '
    # The driver installs nvidia-smi in System32; older ones only under NVSMI.
    "$smi = (Get-Command nvidia-smi -ErrorAction SilentlyContinue | Select-Object -First 1).Source; "
    "if (-not $smi) { $p = Join-Path $env:ProgramFiles 'NVIDIA Corporation\\NVSMI\\nvidia-smi.exe'; "
    "if (Test-Path $p) { $smi = $p } }; "
    "if ($smi) { & $smi "
    + GPU_QUERY
    + " 2>$null | ForEach-Object { 'gpu=' + ($_ -replace ' ', '') } }"
)


@dataclass
class HostStats:
    """One sample. Every field is optional because every source can be absent."""

    cores: int = 0
    #: Hardware threads, which is what `nproc` counts. Reported separately so a
    #: user who knows the machine as "12 threads" sees why the bar says 6.
    threads: int = 0
    #: The instantaneous CPU reading the meter draws, scaled to threads. A
    #: one-element tuple where the host answered with /proc/stat; on a host
    #: with no such counter it falls back to the 1-minute load average.
    load: tuple = ()
    #: One, five and fifteen minute load averages, as the host reported them.
    #: Empty on Windows, which keeps no such average.
    loadavg: tuple = ()
    mem_total_mb: int = 0
    mem_free_mb: int = 0
    #: Whole-PC CPU use in percent, where the host reports it directly (a Job
    #: Server) rather than as a load. None everywhere else.
    cpu_percent: Optional[float] = None
    #: A Job Server's queue, every user's jobs included: running and waiting
    #: counts, None where the host has no such queue.
    queue_running: Optional[int] = None
    queue_waiting: Optional[int] = None
    queue_paused: bool = False
    #: The server's advisory CPU budget and how much of it running jobs hold.
    budget_cpus: int = 0
    reserved_cpus: int = 0
    #: One ``(utilization percent or None, memory used MB, memory total MB)``
    #: per NVIDIA GPU, empty on a host without one.
    gpu_usage: tuple = ()
    #: A Job Server's GPU budget and how many of them running jobs hold.
    budget_gpus: int = 0
    reserved_gpus: int = 0
    #: Empty when the sample was taken; otherwise why it was not.
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error

    @property
    def mem_used_mb(self) -> int:
        if not self.mem_total_mb or not self.mem_free_mb:
            return 0
        return max(0, self.mem_total_mb - self.mem_free_mb)

    @property
    def memory_fraction(self) -> float:
        """Used memory as 0..1, or 0 where the host did not say."""
        if not self.mem_total_mb:
            return 0.0
        return min(1.0, self.mem_used_mb / self.mem_total_mb)

    @property
    def load_fraction(self) -> float:
        """Load against thread usability (logical CPUs), clamped to 0..1.

        A load equal to the thread count is a full machine, which is the
        point the bar should read full at -- not 100 on some arbitrary scale.
        Above that it stays full and the number beside it tells the rest.

        Threads over cores: a host reports both, and a job scheduled on a
        hyperthread is still work the machine is doing, so "how full does
        this look to something submitting more work" is answered by thread
        capacity, not the physical core count underneath it. Falls back to
        cores for a host that did not report a thread count (macOS's sysctl
        branch does not).
        """
        if self.cpu_percent is not None:
            return min(1.0, max(0.0, self.cpu_percent / 100.0))
        denominator = self.threads or self.cores
        if not denominator or not self.load:
            return 0.0
        return min(1.0, max(0.0, self.load[0] / denominator))

    @property
    def gpu_fraction(self) -> Optional[float]:
        """Mean utilization of the GPUs that report one, as 0..1; None without."""
        values = [gpu[0] for gpu in self.gpu_usage if gpu[0] is not None]
        if not values:
            return None
        return min(1.0, max(0.0, sum(values) / len(values) / 100.0))

    @property
    def summary(self) -> str:
        """One line, for the panel and for a tooltip."""
        if self.error:
            return self.error
        parts = []
        if self.cpu_percent is not None:
            parts.append(f"CPU {self.cpu_percent:.0f}%")
        if self.load:
            parts.append("CPU " + " ".join(f"{value:.2f}" for value in self.load))
        if self.loadavg:
            parts.append("load avg " + " ".join(f"{value:.2f}" for value in self.loadavg))
        if self.cores:
            cores = f"{self.cores} cores"
            if self.threads > self.cores:
                cores += f" ({self.threads} threads)"
            parts.append(cores)
        if self.mem_total_mb and self.mem_free_mb:
            parts.append(f"{self.mem_used_mb / 1024:.1f}/{self.mem_total_mb / 1024:.1f} GB")
        elif self.mem_total_mb:
            # Used is unknown on a host with no MemAvailable (macOS, and some
            # containers). Saying "0.0 of 15.6 GB" would be a made-up number.
            parts.append(f"{self.mem_total_mb / 1024:.1f} GB total")
        if self.gpu_fraction is not None:
            count = len(self.gpu_usage)
            parts.append(
                f"GPU {self.gpu_fraction * 100:.0f}%" + (f" ({count} GPUs)" if count > 1 else "")
            )
        if self.queue_text:
            parts.append(self.queue_text)
        return ", ".join(parts) or "no answer"

    @property
    def queue_text(self) -> str:
        """``2 running, 3 waiting`` for a Job Server, empty for any other host."""
        if self.queue_running is None and self.queue_waiting is None:
            return ""
        text = f"{self.queue_running or 0} running, {self.queue_waiting or 0} waiting"
        return text + " (queue paused)" if self.queue_paused else text


def _count(value) -> Optional[int]:
    # bool is an int; a malformed answer must not read as one job.
    return value if type(value) is int and value >= 0 else None


def _megabytes(value) -> int:
    return int(value) if type(value) in (int, float) and value > 0 else 0


def _gpu_usage(readings) -> tuple:
    """The server's ``gpu_usage`` list as HostStats tuples; junk entries are dropped."""
    if not isinstance(readings, list):
        return ()

    def number(value):
        if type(value) in (int, float) and math.isfinite(value) and value >= 0:
            return value
        return None

    usage = []
    for reading in readings:
        if isinstance(reading, dict):
            usage.append(
                (
                    number(reading.get("utilization_percent")),
                    int(number(reading.get("memory_used_mb")) or 0),
                    int(number(reading.get("memory_total_mb")) or 0),
                )
            )
    return tuple(usage)


def from_server(resources) -> HostStats:
    """A Job Server's ``/system/resources`` answer, as a sample.

    Every field is optional: a server older than the whole-PC readings
    reports its queue only, and that is still worth showing.
    """
    if not isinstance(resources, dict):
        return HostStats(error="The server's answer was not understood")
    cpu = resources.get("cpu_percent")
    total = _megabytes(resources.get("memory_total_mb"))
    used = _megabytes(resources.get("memory_used_mb"))
    return HostStats(
        cpu_percent=float(cpu) if type(cpu) in (int, float) and math.isfinite(cpu) else None,
        mem_total_mb=total,
        # Free is what the meter derives use from; zero would read as unknown.
        mem_free_mb=max(1, total - used) if total and used else 0,
        queue_running=_count(resources.get("running")),
        queue_waiting=_count(resources.get("pending")),
        queue_paused=resources.get("paused") is True,
        budget_cpus=_count(resources.get("cpus")) or 0,
        reserved_cpus=_count(resources.get("reserved_cpus")) or 0,
        gpu_usage=_gpu_usage(resources.get("gpu_usage")),
        budget_gpus=_count(resources.get("gpus")) or 0,
        reserved_gpus=_count(resources.get("reserved_gpus")) or 0,
    )


def command_for(powershell: bool) -> str:
    return POWERSHELL_COMMAND if powershell else POSIX_COMMAND


def _numbers(text: str) -> tuple:
    """Every number on one value line, comma- or space-separated, up to three."""
    parsed = [_first_number(part) for part in text.replace(",", " ").split()]
    return tuple(n for n in parsed if n is not None)[:3]


def _first_number(text: str) -> Optional[float]:
    try:
        value = float(text)
        return value if math.isfinite(value) and value >= 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _gpu_line(value: str) -> Optional[tuple]:
    """``index,util,used,total`` from nvidia-smi; ``[N/A]`` utilization is None."""
    fields = value.split(",")
    if len(fields) < 4 or _first_number(fields[0]) is None:
        return None
    util = _first_number(fields[1])
    return (
        min(100.0, util) if util is not None else None,
        int(_first_number(fields[2]) or 0),
        int(_first_number(fields[3]) or 0),
    )


def parse(text: str) -> HostStats:
    """Read the key=value lines, ignoring anything else on the wire.

    A login banner, a stray warning from a dotfile, a blank line: all of it is
    skipped rather than failing the sample. What the host did not say is left
    at zero, and the caller shows a dash for it.
    """
    stats = HostStats()
    for line in (text or "").splitlines():
        key, _, value = line.strip().partition("=")
        key = key.strip().lower()
        value = value.strip()
        if not value:
            continue
        if key == "cores":
            number = _first_number(value)
            stats.cores = int(number) if number else 0
        elif key == "load":
            stats.load = _numbers(value)
        elif key == "loadavg":
            stats.loadavg = _numbers(value)
        elif key == "threads":
            number = _first_number(value)
            stats.threads = int(number) if number else 0
        elif key == "mem_total":
            number = _first_number(value)
            stats.mem_total_mb = int(number) if number else 0
        elif key == "mem_free":
            number = _first_number(value)
            stats.mem_free_mb = int(number) if number else 0
        elif key == "gpu":
            gpu = _gpu_line(value)
            if gpu is not None:
                stats.gpu_usage += (gpu,)
    # A host with no /proc/stat reports no instantaneous CPU at all, and the
    # meter would read zero on a busy machine. Its 1-minute average is the
    # closest true reading, so the meter borrows it.
    if not stats.load and stats.loadavg:
        stats.load = stats.loadavg[:1]
    return stats


__all__ = [
    "POSIX_COMMAND",
    "POWERSHELL_COMMAND",
    "HostStats",
    "command_for",
    "parse",
]


def _whole(value):
    """An int from a server reading, or None for anything else (bool included)."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def server_status(resources, stats: bool = True) -> dict:
    """A Job Server's ``/system/resources`` answer in ``host_status``'s shape.

    Every field is optional: an older server reports fewer of them.
    """
    if not isinstance(resources, dict):
        raise ValueError("The Job Server's answer was not understood")
    report: dict = {"stats": None, "queue": None, "server": resources}
    if stats:
        total = _whole(resources.get("memory_total_mb"))
        used = _whole(resources.get("memory_used_mb"))
        cpu = resources.get("cpu_percent")
        report["stats"] = {
            "cores": _whole(resources.get("cpu_cores")),
            "threads": _whole(resources.get("cpu_threads")),
            "cpu_percent": cpu
            if isinstance(cpu, (int, float)) and not isinstance(cpu, bool)
            else None,
            "load": None,
            "loadavg": None,
            "mem_total_mb": total,
            "mem_free_mb": total - used if total is not None and used is not None else None,
            "mem_used_mb": used,
            "gpu_usage": [list(gpu) for gpu in _gpu_usage(resources.get("gpu_usage"))],
        }
    return report
