"""The handful of commands the plugin runs that are not the job itself.

Making a directory, reading a sentinel, listing outputs, tailing a log: four
things every backend needs and none of them the scheduler's business. They were
POSIX because everything was POSIX, and the native Windows backend is exactly
the case that breaks -- a wrapper written in PowerShell is no use if the
plugin then asks for ``mkdir -p``.

So the dialect follows the *scheduler*, not the transport. The scheduler is
what decides the language of the wrapper and of every status and cancel
command; having the transport choose independently is how the two end up
disagreeing.

``~`` is deliberately handled differently in each. A POSIX shell expands it,
and quoting the whole path would turn it into a literal directory called ``~``.
PowerShell does not expand it at all in a quoted string, so it is resolved to
the user's profile directory before quoting.
"""

from __future__ import annotations

import base64
import re
import shlex
from typing import List, Sequence

from . import remote_paths


#: What :meth:`Dialect.read_files` prints for a file that is not there. The
#: poller turns exactly this word into LOST -- it is how a job killed before
#: its wrapper finished is told apart from one that ended -- so both dialects
#: and the classifier have to agree on it, and none of them may spell it
#: independently.
MISSING = "MISSING"

#: What :meth:`Dialect.exists` prints for a path that is there. Checked before
#: a job is submitted into a directory the user typed, where the alternative is
#: ``mkdir -p`` quietly making the typo and the job running in an empty
#: directory that has none of the files it was supposed to find.
PRESENT = "PRESENT"

#: What :meth:`Dialect.stat` prints first: what the path is, if anything.
FILE = "FILE"
DIRECTORY = "DIRECTORY"


#: Every character PowerShell takes as a single quote: the ASCII one and the
#: four typographic ones, U+2018 to U+201B.
_PS_SINGLE_QUOTES = re.compile("['\u2018\u2019\u201a\u201b]")


def ps_single_quoted(text: str) -> str:
    """``text`` as a PowerShell single-quoted string literal.

    PowerShell closes a single-quoted string on a curly quote as readily as on
    ``'``, so a name like ``Bob\u2019s`` ended the literal early and left the rest
    to be parsed as code unless each of those is doubled too.
    """
    return "'" + _PS_SINGLE_QUOTES.sub(lambda m: m.group(0) * 2, str(text or "")) + "'"


class Dialect:
    """One shell's spelling of the plugin's own housekeeping commands."""

    name = "posix"

    def quote(self, path: str) -> str:
        text = path or ""
        if text == "~":
            return "~"
        if text.startswith("~/"):
            rest = text[2:]
            # Quote only what follows the tilde, or the shell stops expanding it.
            return "~/" + shlex.quote(rest) if rest else "~/"
        return shlex.quote(text)

    def mkdirs(self, path: str) -> str:
        return f"mkdir -p {self.quote(path)}"

    def exists(self, path: str, directory: bool = False) -> str:
        """Print :data:`PRESENT` or :data:`MISSING` for one path."""
        test = "-d" if directory else "-f"
        return f"if [ {test} {self.quote(path)} ]; then echo {PRESENT}; else echo {MISSING}; fi"

    def read_files(self, paths: Sequence[str], mark: str) -> str:
        """One command that prints every file, separated by ``mark``."""
        parts = [
            f'echo "{mark}"; cat {self.quote(path)} 2>/dev/null || echo {MISSING}' for path in paths
        ]
        return "; ".join(parts)

    def list_dir(self, path: str) -> str:
        """List a directory, marking sub-directories with a trailing slash."""
        return f"ls -p -1 {self.quote(path)} 2>/dev/null || true"

    def list_tree(self, path: str, depth: int) -> str:
        """Files up to ``depth`` levels down, named relative to ``path``.

        Run from inside the directory so the names come back relative with no
        printf extension: -printf is GNU find only, and a cluster login node is
        as likely to be BSD or macOS. A link to a file is listed like the file,
        as :meth:`list_dir` does; links to directories are not followed.
        """
        return (
            f"cd {self.quote(path)} 2>/dev/null && "
            f"find . -maxdepth {int(depth)} "
            r"\( -type f -o -type l -exec test -f {} \; \) -print 2>/dev/null | sed 's|^\./||' || true"
        )

    def move(self, source: str, destination: str) -> str:
        """Replace ``destination`` with ``source`` in one rename."""
        return f"mv -f {self.quote(source)} {self.quote(destination)}"

    def where_am_i(self, path: str) -> str:
        """The absolute directory, the account and the machine, one per line.

        What a job record needs and the submitting side cannot know: ``~``
        and a relative remote root mean nothing once copied elsewhere.
        """
        return (
            f"cd {self.quote(path)} 2>/dev/null && pwd -P && "
            "(id -un 2>/dev/null || whoami) && (hostname 2>/dev/null || uname -n)"
        )

    def find_named(self, path: str, depth: int, prefix: str) -> str:
        """Files under ``path`` whose name starts with ``prefix``, relative."""
        return (
            f"cd {self.quote(path)} 2>/dev/null && "
            f"find . -maxdepth {int(depth)} -type f -name {shlex.quote(prefix + '*')} "
            "2>/dev/null | sed 's|^\\./||' || true"
        )

    def tail(self, path: str, lines: int) -> str:
        return f"tail -n {int(lines)} {self.quote(path)} 2>&1 || true"

    def stat(self, path: str, digest: bool = True) -> str:
        """What a path is: :data:`FILE` then its size and sha256, :data:`DIRECTORY`,
        or :data:`MISSING`.

        Three digest tools, because none is everywhere: ``sha256sum`` is GNU,
        ``shasum`` ships with Perl on macOS and BSD, and ``openssl`` is on
        nearly every machine that has neither.
        """
        quoted = self.quote(path)
        hashing = (
            f"; (sha256sum {quoted} || shasum -a 256 {quoted} || openssl dgst -sha256 -r {quoted})"
            " 2>/dev/null | awk 'NR==1{print $1}'"
            if digest
            else ""
        )
        return (
            f"if [ -d {quoted} ]; then echo {DIRECTORY}; "
            f"elif [ -f {quoted} ]; then echo {FILE}; wc -c < {quoted} | tr -d ' '{hashing}; "
            f"else echo {MISSING}; fi"
        )

    def copy(self, source: str, destination: str) -> str:
        """Copy one file to another path, both already on this host.

        Used to relay a file from one job's directory into another's without
        it ever leaving the machine -- a previous job's checkpoint or
        geometry, reused by a new one.
        """
        return f"cp -f -- {self.quote(source)} {self.quote(destination)}"

    def relay_lines(self, source_dir: str, filenames: Sequence[str]) -> List[str]:
        """Script lines that copy each of ``filenames`` in from ``source_dir``.

        Written into the wrapper itself, to run once it has already ``cd``ed
        into the new job's own directory -- not as a command sent ahead of
        submission. That is what lets this relay from a job that has not
        finished yet: a queue's own dependency (or the no-queue wrapper's own
        wait) already holds this job's *start* until the predecessor is done,
        so by the time these lines run, the file is there to copy whether the
        source job was already finished when it was chosen or not.

        A name containing ``/`` is one directory down (see
        ``structure_relay.TAG_RE``'s nested form) and gets its folder made
        first. A failed copy fails the job outright, with a clear message in
        its own log, rather than letting the payload run against a file that
        never arrived.
        """
        lines: List[str] = []
        for name in filenames:
            source = remote_paths.join(source_dir, name)
            if "/" in name:
                # ./ so a folder named -x is not read by mkdir as an option.
                lines.append(self.mkdirs("./" + remote_paths.dirname(name)))
            # Quoted, not interpolated raw: a file name may contain a single
            # quote, which closed the message's own quoting and left the rest
            # of the name being read as shell words.
            message = shlex.quote(f"Job Manager: could not copy {name} from the relay source")
            lines.append(f"{self.copy(source, name)} || {{ echo {message} >&2; exit 1; }}")
        return lines

    def run_in(self, directory: str, command: str) -> str:
        """Run a command with the job directory as the working directory."""
        return f"cd {self.quote(directory)} && {command}"

    def probe(self) -> str:
        return "echo moleditpy_ok && hostname"


class PowerShellDialect(Dialect):
    """The same four things, for a host with no POSIX shell at all."""

    name = "powershell"

    def quote(self, path: str) -> str:
        # ~ is left alone. PowerShell's own path resolver expands a leading
        # tilde for every provider cmdlet used here, quoted or not, -LiteralPath
        # included. Expanding it locally instead put *this* machine's profile
        # directory into a command meant for a remote Windows host, so a host
        # whose user name differs -- the ordinary case -- had its job directory
        # created, read and polled under a path belonging to nobody there. It
        # also disagreed with schedulers.windows.ps_quote, which never expanded
        # it, so the runner queue and the plugin's own housekeeping commands
        # were pointed at two different directories on the same host.
        return ps_single_quoted(path)

    def mkdirs(self, path: str) -> str:
        # -Force is the -p: it creates parents and is silent when the directory
        # already exists, which every caller relies on.
        return f"New-Item -ItemType Directory -Force -Path {self.quote(path)} | Out-Null"

    def exists(self, path: str, directory: bool = False) -> str:
        kind = "Container" if directory else "Leaf"
        quoted = self.quote(path)
        return (
            f"if (Test-Path -LiteralPath {quoted} -PathType {kind}) "
            f"{{ '{PRESENT}' }} else {{ '{MISSING}' }}"
        )

    def read_files(self, paths: Sequence[str], mark: str) -> str:
        parts: List[str] = []
        for path in paths:
            quoted = self.quote(path)
            parts.append(
                f"Write-Output '{mark}'; "
                f"if (Test-Path -LiteralPath {quoted}) "
                f"{{ Get-Content -LiteralPath {quoted} }} "
                f"else {{ Write-Output '{MISSING}' }}"
            )
        return "; ".join(parts)

    def list_dir(self, path: str) -> str:
        quoted = self.quote(path)
        return (
            f"if (Test-Path -LiteralPath {quoted}) {{ "
            f"Get-ChildItem -LiteralPath {quoted} -Force | ForEach-Object {{ "
            "if ($_.PSIsContainer) { $_.Name + '/' } else { $_.Name } } }"
        )

    def list_tree(self, path: str, depth: int) -> str:
        """The same, recursively, named relative to ``path``.

        Reported with forward slashes, so one matcher serves both dialects and
        a pattern written for a cluster means the same thing on Windows.
        The root is taken from ``Get-Item``, not ``Resolve-Path``: given an
        8.3 short path (``RUNNER~1``), Resolve-Path keeps it short while the
        files come back under the long name, and cutting one by the other's
        length garbled every name.
        """
        quoted = self.quote(path)
        separator = "'\\'"
        return (
            f"if (Test-Path -LiteralPath {quoted}) {{ "
            f"$root = (Get-Item -LiteralPath {quoted} -Force).FullName.TrimEnd({separator}) "
            f"+ {separator}; "
            f"Get-ChildItem -LiteralPath {quoted} -Force -Recurse -Depth {int(depth) - 1} "
            "-File | ForEach-Object { "
            f"$_.FullName.Substring($root.Length).Replace({separator}, '/') }} }}"
        )

    def move(self, source: str, destination: str) -> str:
        return (
            f"Move-Item -LiteralPath {self.quote(source)} "
            f"-Destination {self.quote(destination)} -Force"
        )

    def where_am_i(self, path: str) -> str:
        return (
            f"Set-Location -LiteralPath {self.quote(path)} -ErrorAction Stop; "
            "(Get-Location).ProviderPath; "
            "[Environment]::UserName; [System.Net.Dns]::GetHostName()"
        )

    def find_named(self, path: str, depth: int, prefix: str) -> str:
        quoted = self.quote(path)
        separator = "'\\'"
        pattern = self.quote(prefix + "*")
        return (
            f"if (Test-Path -LiteralPath {quoted}) {{ "
            f"$root = (Get-Item -LiteralPath {quoted} -Force).FullName.TrimEnd({separator}) "
            f"+ {separator}; "
            f"Get-ChildItem -LiteralPath {quoted} -Force -Recurse -Depth {int(depth) - 1} "
            f"-File -Filter {pattern} | ForEach-Object {{ "
            f"$_.FullName.Substring($root.Length).Replace({separator}, '/') }} }}"
        )

    def tail(self, path: str, lines: int) -> str:
        quoted = self.quote(path)
        return (
            f"if (Test-Path -LiteralPath {quoted}) "
            f"{{ Get-Content -LiteralPath {quoted} -Tail {int(lines)} }}"
        )

    def stat(self, path: str, digest: bool = True) -> str:
        quoted = self.quote(path)
        hashing = (
            f"; (Get-FileHash -LiteralPath {quoted} -Algorithm SHA256).Hash.ToLower()"
            if digest
            else ""
        )
        return (
            f"if (Test-Path -LiteralPath {quoted} -PathType Container) {{ '{DIRECTORY}' }} "
            f"elseif (Test-Path -LiteralPath {quoted} -PathType Leaf) {{ '{FILE}'; "
            f"(Get-Item -LiteralPath {quoted}).Length{hashing} }} "
            f"else {{ '{MISSING}' }}"
        )

    def copy(self, source: str, destination: str) -> str:
        return (
            f"Copy-Item -LiteralPath {self.quote(source)} "
            f"-Destination {self.quote(destination)} -Force"
        )

    def relay_lines(self, source_dir: str, filenames: Sequence[str]) -> List[str]:
        # Placed inside the wrapper's own try{} (see windows.py), so a missing
        # source has to *throw* rather than call exit directly: exit inside
        # try does not reliably reach the catch block that records the
        # failure, while a terminating error does, the same way a payload
        # that throws is already handled. $ErrorActionPreference is
        # 'Continue' for the rest of the job, so Copy-Item's own error is not
        # trusted to be terminating either -- checked with Test-Path first.
        lines: List[str] = []
        for name in filenames:
            source = remote_paths.join(source_dir, name)
            if "/" in name:
                lines.append(self.mkdirs(remote_paths.dirname(name)))
            quoted_source = self.quote(source)
            # Quoted the same way and for the same reason as the POSIX branch:
            # a single quote in the name closed the message's own string.
            message = self.quote(f"Job Manager: could not copy {name} from the relay source")
            lines.append(
                f"if (-not (Test-Path -LiteralPath {quoted_source})) {{ throw {message} }}"
            )
            lines.append(self.copy(source, name))
        return lines

    def run_in(self, directory: str, command: str) -> str:
        # `;` not `&&`: Windows PowerShell 5.1 has no pipeline chain operators
        # at all, and `&&` there is a parser error rather than a no-op.
        # Stop, or a missing directory is reported and the command runs anyway
        # wherever the session started.
        return f"Set-Location -LiteralPath {self.quote(directory)} -ErrorAction Stop; {command}"

    def probe(self) -> str:
        return "'moleditpy_ok'; [System.Net.Dns]::GetHostName()"


POSIX = Dialect()
POWERSHELL = PowerShellDialect()


def powershell_encoded(command: str) -> str:
    """``command`` as a self-contained ``powershell -EncodedCommand`` line.

    This is what makes a Windows host reachable over SSH. Everything the plugin
    sends such a host is PowerShell, and OpenSSH on Windows hands a command to
    whatever the server has configured as its default shell -- which is cmd.exe
    unless somebody changed it, and cmd is not PowerShell. Sending the source
    through cmd (or through a POSIX shell on the way out) mangles it: quotes,
    ``$``, ``&`` and ``|`` all mean something to those shells too.

    UTF-16LE base64 has no such characters in it, so the command survives any
    number of shells between here and PowerShell, and works whether the far end
    defaults to cmd or to PowerShell.
    """
    encoded = base64.b64encode((command or "").encode("utf-16-le")).decode("ascii")
    return f"powershell -NoProfile -NonInteractive -EncodedCommand {encoded}"


def wrap_remote(host, command: str) -> str:
    """What actually goes down the wire to ``host`` for ``command``.

    Only a Windows host is wrapped, and only over a network: the local backend
    starts PowerShell itself, so there is nothing in between to protect it from.
    """
    from .models import BACKEND_LOCAL, BACKEND_WSL, SCHEDULER_WINDOWS

    if getattr(host, "scheduler", "") != SCHEDULER_WINDOWS:
        return command
    if getattr(host, "backend", "") in (BACKEND_LOCAL, BACKEND_WSL):
        return command
    return powershell_encoded(command)


def for_host(host) -> Dialect:
    """The dialect this host's commands are written in."""
    from .models import SCHEDULER_WINDOWS

    return POWERSHELL if getattr(host, "scheduler", "") == SCHEDULER_WINDOWS else POSIX


__all__ = [
    "DIRECTORY",
    "FILE",
    "MISSING",
    "PRESENT",
    "POSIX",
    "POWERSHELL",
    "Dialect",
    "PowerShellDialect",
    "for_host",
    "powershell_encoded",
    "wrap_remote",
]
