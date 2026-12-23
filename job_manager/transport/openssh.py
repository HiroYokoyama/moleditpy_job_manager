"""Transport that shells out to the system OpenSSH client.

Chosen as the default because it inherits everything the user has already
configured: ``~/.ssh/config``, agent keys, ``ProxyJump`` bastions, per-host
options. It needs no third-party package -- ``ssh``/``scp`` ship with Windows
10+, macOS and every Linux distribution.

``BatchMode=yes`` is deliberate. Without it a host that wants a password would
silently block a worker thread on a prompt nobody can see. With it, ssh fails
fast and the user is told to use a key, an agent, or the paramiko backend.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
from typing import List, Optional

from .. import remote_paths
from .base import (
    HOST_KEY_PROBLEM_CHANGED,
    CommandResult,
    HostKeyChanged,
    HostKeyRejected,
    Transport,
    TransportError,
    host_key_problem,
    utf8_output,
)

#: ControlMaster multiplexing needs a unix socket; OpenSSH-for-Windows has none.
SUPPORTS_MULTIPLEXING = os.name != "nt"

_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

# %C is a fixed-length hash of user, host and port. The literal %r@%h:%p under
# macOS's long per-user temp dir passed the 104-byte unix socket limit, and
# every ssh and scp then failed with "ControlPath too long".
_CONTROL_NAME = "cm-%C"
_MAX_CONTROL_BASE = 40


def _make_control_dir() -> str:
    base = tempfile.gettempdir()
    if len(base) > _MAX_CONTROL_BASE and os.path.isdir("/tmp"):
        try:
            return tempfile.mkdtemp(prefix="mpjssh_", dir="/tmp")
        except OSError:
            logging.debug("Job Manager: no control directory under /tmp", exc_info=True)
    return tempfile.mkdtemp(prefix="mpjssh_")


#: Bytes per second below which an upload counts as stalled.
_SLOWEST_UPLOAD = 100_000


def _size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _run_while_growing(argv, timeout: int, path: str, options: dict):
    """``subprocess.run`` whose time limit starts again while ``path`` grows.

    The size of a download is not known beforehand, and a large result over a
    slow link is not a stalled one.
    """
    with subprocess.Popen(
        argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options
    ) as process:
        seen = _size(path)
        while True:
            try:
                output, errors = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                now = _size(path)
                if now > seen:
                    seen = now
                    continue
                process.kill()
                process.communicate()
                raise
            return subprocess.CompletedProcess(argv, process.returncode, output, errors)


class OpenSSHTransport(Transport):
    """Runs one ``ssh``/``scp`` process per operation."""

    def __init__(self, host, ssh_exe: str = "ssh", scp_exe: str = "scp") -> None:
        super().__init__(host)
        self.ssh_exe = ssh_exe
        self.scp_exe = scp_exe
        self._control_dir: Optional[str] = None
        self._scp_sftp: Optional[bool] = None

    # --- option assembly ----------------------------------------------------

    def _control_path(self) -> Optional[str]:
        if not SUPPORTS_MULTIPLEXING:
            return None
        if self._control_dir is None:
            self._control_dir = _make_control_dir()
        return os.path.join(self._control_dir, _CONTROL_NAME)

    def _common_options(self) -> List[str]:
        host = self.host
        opts: List[str] = [
            "-o",
            "BatchMode=yes",
            "-o",
            f"ConnectTimeout={int(host.connect_timeout or 10)}",
        ]
        control_path = self._control_path()
        if control_path:
            opts += [
                "-o",
                "ControlMaster=auto",
                "-o",
                f"ControlPath={control_path}",
                "-o",
                "ControlPersist=300",
            ]
        if host.key_path:
            opts += ["-i", host.key_path, "-o", "IdentitiesOnly=yes"]
        if host.jump_host:
            if host.jump_host.strip().startswith("-"):
                # Read as an option the same way as a destination: see _target.
                raise TransportError(f"Not a valid jump host: {host.jump_host!r}")
            opts += ["-J", host.jump_host]
        for option in host.ssh_options or []:
            option = option.strip()
            if option:
                opts += ["-o", option]
        return opts

    def _target(self) -> str:
        """The destination, refused when ssh or scp would read it as an option.

        It is passed where both still parse options, so a hostname or user
        beginning with "-" -- "-oProxyCommand=..." -- would run a local command.
        """
        host = self.host
        target = host.target
        parts = (target, host.hostname or "", host.username or "")
        if not target or any(part.startswith("-") for part in parts):
            raise TransportError(f"Not a valid SSH destination: {target!r}")
        return target

    def _ssh_argv(self, cmd: str) -> List[str]:
        host = self.host
        argv = [self.ssh_exe] + self._common_options()
        if host.port and int(host.port) != 22:
            argv += ["-p", str(int(host.port))]
        argv += [self._target(), "--", cmd]
        return argv

    def _scp_argv(self, source: str, destination: str) -> List[str]:
        host = self.host
        argv = [self.scp_exe, "-q"] + self._common_options()
        if host.port and int(host.port) != 22:
            # scp spells the port -P, unlike ssh.
            argv += ["-P", str(int(host.port))]
        argv += [source, destination]
        return argv

    # --- execution ----------------------------------------------------------

    def _spawn(self, argv: List[str], timeout: int, what: str, growing: str = "") -> CommandResult:
        """Run ssh or scp; ``growing`` is the local file a download fills."""
        options = {
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "creationflags": _NO_WINDOW,
        }
        try:
            if growing:
                proc = _run_while_growing(argv, timeout, growing, options)
            else:
                proc = subprocess.run(argv, capture_output=True, timeout=timeout, **options)
        except FileNotFoundError as exc:
            raise TransportError(
                f"{argv[0]} not found. Install an OpenSSH client or use the paramiko backend."
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise TransportError(f"{what} timed out after {timeout}s") from exc

        stderr = proc.stderr or ""
        if proc.returncode == 255 or "Host key verification failed" in stderr:
            lowered = stderr.lower()
            if "host key verification failed" in lowered:
                if host_key_problem(stderr) == HOST_KEY_PROBLEM_CHANGED:
                    raise HostKeyChanged(self.host.hostname, stderr.strip())
                raise HostKeyRejected(self.host.hostname, stderr.strip())
            if "permission denied" in lowered or "authentication" in lowered:
                raise TransportError(
                    "SSH authentication failed. The OpenSSH backend runs in batch mode "
                    "(key or agent only) -- switch this host to the paramiko backend "
                    f"for password login.\n{stderr.strip()[:300]}"
                )
        return CommandResult(proc.returncode, proc.stdout or "", stderr)

    def run(self, cmd: str, timeout: Optional[int] = None) -> CommandResult:
        from .. import dialect

        # A Windows host is sent base64 PowerShell: see dialect.wrap_remote.
        wrapped = dialect.wrap_remote(
            self.host,
            utf8_output(self.host, remote_paths.wrap_login(cmd, self.host.environment_commands())),
        )
        limit = int(timeout or self.host.command_timeout or 60)
        return self._spawn(self._ssh_argv(wrapped), limit, "remote command")

    def _scp_uses_sftp(self) -> bool:
        """OpenSSH 9 switched the default protocol and its path-quoting rules."""
        if self._scp_sftp is None:
            self._scp_sftp = False
            try:
                version = subprocess.run(
                    [self.ssh_exe, "-V"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    creationflags=_NO_WINDOW,
                )
                match = re.search(
                    r"OpenSSH(?:_for_Windows)?_(\d+)\.(\d+)",
                    (version.stdout or "") + (version.stderr or ""),
                )
                if match:
                    self._scp_sftp = int(match.group(1)) >= 9
            except (OSError, subprocess.TimeoutExpired):
                # Keep legacy quoting on an unknown client: a literal quote on
                # SFTP fails a transfer; omitting it on SCP could execute text.
                pass
        return self._scp_sftp

    def _remote_spec(self, remote_path: str, *, download: bool = False) -> str:
        target = self._target()
        if not self._scp_uses_sftp():
            if download:
                # Legacy scp checks the received basename with fnmatch() on
                # the original argument. Quoting the entire path leaves a
                # trailing quote in that pattern when a parent has spaces.
                # Quote parents separately and backslash-escape the basename
                # for both the remote shell and scp's strict name check.
                directory, separator, name = str(remote_path).rpartition("/")
                if any(char in name for char in "\r\n\0"):
                    raise TransportError(
                        "Legacy SCP cannot transfer filenames containing line breaks or NUL"
                    )
                basename = re.sub(r"([^a-zA-Z0-9_@%+=:,.-])", r"\\\1", name)
                parent = remote_paths.quote(directory) if directory else ("" if separator else ".")
                return f"{target}:{parent}/{basename}"
            return f"{target}:{remote_paths.quote(remote_path)}"
        path = str(remote_path)
        if download:
            # The SFTP download side performs glob expansion even though the
            # caller supplied one literal file, e.g. calculation[1].out.
            path = "".join("\\" + char if char in "\\*?[]" else char for char in path)
        return f"{target}:{path}"

    def upload(self, local_path: str, remote_path: str) -> None:
        argv = self._scp_argv(local_path, self._remote_spec(remote_path))
        limit = int(self.host.command_timeout or 60) * 10
        limit += _size(local_path) // _SLOWEST_UPLOAD
        result = self._spawn(argv, limit, "upload")
        if not result.ok:
            raise TransportError(
                f"Upload of {os.path.basename(local_path)} failed: "
                f"{(result.stderr or result.stdout).strip()[:300]}"
            )

    def download(self, remote_path: str, local_path: str) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(local_path)), exist_ok=True)
        argv = self._scp_argv(self._remote_spec(remote_path, download=True), local_path)
        result = self._spawn(
            argv, int(self.host.command_timeout or 60) * 10, "download", growing=local_path
        )
        if not result.ok:
            raise TransportError(
                f"Download of {remote_path} failed: "
                f"{(result.stderr or result.stdout).strip()[:300]}"
            )

    def close(self) -> None:
        # Not _control_path(): that *creates* the directory when there is none,
        # so a second close (or a close of a transport that never ran anything)
        # made a temp dir and spawned an ssh only to tear both down again.
        if self._control_dir is not None:
            control_path = os.path.join(self._control_dir, _CONTROL_NAME)
            try:
                subprocess.run(
                    [
                        self.ssh_exe,
                        "-O",
                        "exit",
                        "-o",
                        f"ControlPath={control_path}",
                        self._target(),
                    ],
                    capture_output=True,
                    timeout=10,
                    creationflags=_NO_WINDOW,
                )
            except (OSError, subprocess.SubprocessError, TransportError):
                logging.debug("Job Manager: ControlMaster exit failed", exc_info=True)
        if self._control_dir and os.path.isdir(self._control_dir):
            # rmtree, not rmdir: a host that stopped answering leaves its
            # ControlMaster socket behind, `ssh -O exit` above cannot reach it,
            # and rmdir then fails on the non-empty directory. A transport is
            # opened per operation, so an unreachable host quietly left one
            # temp directory per poll in the user's temp folder for the whole
            # session.
            shutil.rmtree(self._control_dir, ignore_errors=True)
        self._control_dir = None
