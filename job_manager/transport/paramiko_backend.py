"""Optional transport built on paramiko.

Needed only for hosts that require a password (the OpenSSH backend runs in
batch mode and cannot answer a prompt) or where one persistent connection is
preferable to a process per command.

paramiko is *not* declared in ``PLUGIN_DEPENDENCIES``: the default backend
needs nothing, so installing it for every user would be gratuitous. The import
is guarded and this module stays importable on a bare ``pip install pytest``.

Unknown host keys are **rejected**, never auto-added. The UI turns the
resulting :class:`HostKeyRejected` into an explicit confirmation before the
fingerprint is written to ``known_hosts``.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import time
import os
import threading
from typing import Optional

from .. import known_hosts, remote_paths
from .base import (
    CommandResult,
    HostKeyChanged,
    HostKeyRejected,
    Transport,
    TransportError,
    utf8_output,
)

try:
    import paramiko
except (ImportError, TypeError):  # pragma: no cover - exercised via the flag
    paramiko = None


PARAMIKO_AVAILABLE = paramiko is not None

if PARAMIKO_AVAILABLE:
    # paramiko announces every connection and every successful authentication
    # at INFO -- "Connected (version 2.0...)", "Authentication (publickey)
    # successful!" -- straight into the application's log. One line per SSH
    # session is noise in a plugin that opens one per poll, and the host panel
    # opens one per host. Warnings and errors still come through, and anyone
    # debugging a connection can set the level back:
    #     logging.getLogger("paramiko").setLevel(logging.DEBUG)
    logging.getLogger("paramiko").setLevel(logging.WARNING)

INSTALL_HINT = "paramiko is not installed. Run: pip install paramiko"


def known_hosts_path() -> str:
    return os.path.join(os.path.expanduser("~"), ".ssh", "known_hosts")


def ssh_config_path() -> str:
    return os.path.join(os.path.expanduser("~"), ".ssh", "config")


def ssh_config_for(hostname: str) -> dict:
    """The ``~/.ssh/config`` stanza for ``hostname``, or {} if there is none.

    The OpenSSH backend gets this for free by shelling out to ``ssh``; paramiko
    reads no config at all, so a host that only works because of an alias, a
    per-host ``User``, ``Port`` or ``IdentityFile`` would fail here for reasons
    the user cannot see. ProxyJump is deliberately *not* honoured: paramiko
    needs a real channel for it, and silently ignoring the bastion would be
    worse than the explicit error the caller raises.
    """
    config_class = getattr(paramiko, "SSHConfig", None)
    if config_class is None:
        return {}
    path = ssh_config_path()
    if not os.path.exists(path):
        return {}
    config = config_class()
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            config.parse(handle)
    except (OSError, ValueError, paramiko.SSHException):
        logging.warning("Job Manager: could not parse %s", path)
        return {}
    return dict(config.lookup(hostname) or {})


def load_known_hosts(store, path: Optional[str] = None) -> int:
    """Put the user's known keys into ``store``; returns how many were taken.

    One line at a time, because paramiko's own loader raises on the first
    ``@cert-authority`` or ``@revoked`` line and takes nothing after it: a site
    running an SSH CA could not use this backend at all. A revoked key is left
    out, so the host presenting it is refused as unknown before anything is
    sent to it. A certificate authority is skipped: paramiko cannot verify a
    host certificate, and the host's plain key decides instead.
    """
    entry_class = getattr(getattr(paramiko, "hostkeys", None), "HostKeyEntry", None)
    if entry_class is None:
        return 0
    taken = 0
    entries = known_hosts.parse(path or known_hosts_path())
    for entry in known_hosts.usable(entries):
        try:
            parsed = entry_class.from_line(entry.line)
        except Exception:  # noqa: BLE001 - a key type paramiko does not know
            continue
        if parsed is None or parsed.key is None:
            continue
        for name in parsed.hostnames:
            store.add(name, parsed.key.get_name(), parsed.key)
            taken += 1
    return taken


class ParamikoTransport(Transport):
    """One long-lived SSHClient per host, guarded by a lock."""

    def __init__(self, host, password: Optional[str] = None) -> None:
        super().__init__(host)
        self.password = password
        self._client = None
        self._sftp = None
        #: The remote home directory, resolved once per connection.
        self._home = ""
        self._lock = threading.RLock()

    # --- connection ---------------------------------------------------------

    def _connect(self):
        if paramiko is None:
            raise TransportError(INSTALL_HINT)
        client = paramiko.SSHClient()
        load_known_hosts(client.get_host_keys())
        client.set_missing_host_key_policy(paramiko.RejectPolicy())

        host = self.host
        # The profile always wins; ssh_config only fills in what it leaves blank.
        ssh_config = ssh_config_for(host.hostname)
        # A profile left on the default port is not a profile that asked for 22:
        # `port` has a default and so is never blank, which meant `or` never
        # reached the config and a `Port 2222` stanza was silently ignored --
        # while the OpenSSH backend, which omits -p for 22 and lets ssh read the
        # config itself, honoured it. The two backends have to agree.
        port = int(host.port or 22)
        if port == 22:
            port = int(ssh_config.get("port") or 22)
        kwargs = {
            "hostname": ssh_config.get("hostname") or host.hostname,
            "port": port,
            "username": host.username or ssh_config.get("user") or None,
            "timeout": int(host.connect_timeout or 10),
            "allow_agent": True,
            "look_for_keys": True,
        }
        if host.jump_host or ssh_config.get("proxyjump"):
            raise TransportError(
                "The paramiko backend cannot use a jump host. Use the OpenSSH "
                "backend for this host, which honours ProxyJump from ~/.ssh/config."
            )
        identities = ssh_config.get("identityfile") or []
        if host.key_path:
            kwargs["key_filename"] = os.path.expanduser(host.key_path)
        elif identities:
            kwargs["key_filename"] = [os.path.expanduser(p) for p in identities]
        if self.password:
            kwargs["password"] = self.password

        try:
            client.connect(**kwargs)
        except paramiko.SSHException as exc:
            client.close()
            message = str(exc)
            if isinstance(exc, paramiko.BadHostKeyException):
                raise HostKeyChanged(host.hostname, message) from exc
            if "not found in known_hosts" in message:
                raise HostKeyRejected(host.hostname, message) from exc
            raise TransportError(f"SSH connection failed: {message}") from exc
        except OSError as exc:
            client.close()
            raise TransportError(f"SSH connection failed: {exc}") from exc
        return client

    def _ensure_client(self):
        with self._lock:
            transport = self._client.get_transport() if self._client else None
            if transport is None or not transport.is_active():
                self.close()
                # A reconnection may land on a different machine behind the same
                # name, so a home directory learnt from the old one is dropped.
                self._home = ""
                self._client = self._connect()
            return self._client

    def _ensure_sftp(self):
        with self._lock:
            client = self._ensure_client()
            if self._sftp is None:
                self._sftp = client.open_sftp()
            return self._sftp

    # --- operations ---------------------------------------------------------

    def run(self, cmd: str, timeout: Optional[int] = None) -> CommandResult:
        from .. import dialect

        # A Windows host is sent base64 PowerShell: see dialect.wrap_remote.
        wrapped = dialect.wrap_remote(
            self.host,
            utf8_output(self.host, remote_paths.wrap_login(cmd, self.host.environment_commands())),
        )
        limit = int(timeout or self.host.command_timeout or 60)
        with self._lock:
            client = self._ensure_client()
            try:
                _stdin, stdout, stderr = client.exec_command(wrapped, timeout=limit)
                channel = stdout.channel
                out_chunks, err_chunks = [], []
                deadline = time.monotonic() + limit
                try:
                    while True:
                        # Both streams share an SSH window. Reading stdout to EOF
                        # first deadlocks if stderr fills that window.
                        if channel.recv_ready():
                            out_chunks.append(channel.recv(65536))
                        if channel.recv_stderr_ready():
                            err_chunks.append(channel.recv_stderr(65536))
                        if (
                            channel.exit_status_ready()
                            and not channel.recv_ready()
                            and not channel.recv_stderr_ready()
                        ):
                            break
                        if time.monotonic() >= deadline:
                            raise TimeoutError("SSH command timed out")
                        time.sleep(0.005)
                    rc = channel.recv_exit_status()
                finally:
                    channel.close()
                out = b"".join(out_chunks).decode("utf-8", errors="replace")
                err = b"".join(err_chunks).decode("utf-8", errors="replace")
            except Exception as exc:  # paramiko raises a wide family here
                raise TransportError(f"Remote command failed: {exc}") from exc
        return CommandResult(rc, out, err)

    def _expand_remote(self, path: str) -> str:
        """SFTP has no shell, so ``~`` must be resolved before use.

        Cached for the life of the connection. Every remote path this plugin
        builds starts at ``~/moleditpy_jobs``, so without this a submission ran
        one extra command per uploaded file, and a download ran one per fetched
        result -- to ask an unchanging question.
        """
        if path != "~" and not path.startswith(("~/", "~\\")):
            return path
        with self._lock:
            if not self._home:
                if self.host.scheduler == "windows":
                    self._home = self._ensure_sftp().normalize(".")
                else:
                    result = self.run('printf %s "$HOME"', timeout=20)
                    result.check("resolve remote home")
                    self._home = (result.stdout or "").strip()
            if not self._home:
                raise TransportError("Could not resolve the remote home directory")
            return self._home + path[1:]

    def upload(self, local_path: str, remote_path: str) -> None:
        sftp = self._ensure_sftp()
        try:
            sftp.put(local_path, self._expand_remote(remote_path))
        except OSError as exc:
            raise TransportError(f"Upload of {os.path.basename(local_path)} failed: {exc}") from exc

    def download(self, remote_path: str, local_path: str) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(local_path)), exist_ok=True)
        sftp = self._ensure_sftp()
        try:
            sftp.get(self._expand_remote(remote_path), local_path)
        except OSError as exc:
            raise TransportError(f"Download of {remote_path} failed: {exc}") from exc

    def close(self) -> None:
        with self._lock:
            for handle in (self._sftp, self._client):
                try:
                    if handle is not None:
                        handle.close()
                except Exception:
                    logging.debug("Job Manager: transport close failed", exc_info=True)
            self._sftp = None
            self._client = None
            self._home = ""


def key_fingerprint(key) -> str:
    """``SHA256:0Rr...`` -- the string ``ssh-keygen -l`` and ``ssh`` itself print.

    Not ``key.get_fingerprint().hex()``, which is the MD5 digest: OpenSSH
    stopped showing that in 6.8, so it is not something a user can compare
    against their site's published fingerprint or against what `ssh` says. A
    fingerprint nobody can check is decoration.
    """
    digest = hashlib.sha256(key.asbytes()).digest()
    return "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")


def read_host_key(hostname: str, port: int = 22) -> tuple:
    """The key the host is offering right now, as ``(key, hostname, port)``.

    Separate from :func:`add_host_key` so the caller can *show* the
    fingerprint and have it accepted or refused before anything is written.
    Asking first and confirming afterwards is not trust on first use, it is
    trust on first sight.
    """
    if paramiko is None:
        raise TransportError(INSTALL_HINT)
    # Resolve through ssh_config first: the fingerprint has to be filed under
    # the name the connection will actually verify, not under an alias.
    ssh_config = ssh_config_for(hostname)
    hostname = ssh_config.get("hostname") or hostname
    # The same rule as _connect: 22 is the profile's default, not a request,
    # so a `Port` stanza wins over it. `port or ...` never reached the config,
    # and the key was then read from -- and filed under -- a port the
    # connection does not use, which asked about the same host key for ever.
    port = int(port or 22)
    if port == 22:
        port = int(ssh_config.get("port") or 22)
    transport = None
    sock = None
    try:
        import socket

        sock = socket.create_connection((hostname, int(port or 22)), timeout=10)
        transport = paramiko.Transport(sock)
        transport.start_client(timeout=10)
        key = transport.get_remote_server_key()
    except Exception as exc:
        raise TransportError(f"Could not read host key for {hostname}: {exc}") from exc
    finally:
        if transport is not None:
            try:
                transport.close()
            except Exception:
                logging.debug("Job Manager: host-key probe close failed", exc_info=True)
        elif sock is not None:
            try:
                sock.close()
            except OSError:
                logging.debug("Job Manager: host-key probe socket close failed")
    return key, hostname, port


def add_host_key(key, hostname: str, port: int = 22) -> str:
    """Append ``key`` to ``known_hosts``; returns its fingerprint.

    Only called after the user has been shown that fingerprint and agreed to
    it -- see :func:`read_host_key`. One line is appended and nothing else in
    the file is touched; a host that already has a different key of this type
    is refused, never replaced.
    """
    if paramiko is None:
        raise TransportError(INSTALL_HINT)
    blob = base64.b64encode(key.asbytes()).decode("ascii")
    try:
        known_hosts.append(known_hosts_path(), hostname, int(port or 22), key.get_name(), blob)
    except known_hosts.KnownHostConflict as exc:
        # Reached when the caller asked about a host that was never unknown.
        raise HostKeyChanged(hostname, str(exc)) from exc
    except OSError as exc:
        raise TransportError(f"Could not write {known_hosts_path()}: {exc}") from exc
    return key_fingerprint(key)


def trust_host_key(hostname: str, port: int = 22) -> str:
    """Read the host's key and file it in one step, for a caller with no UI."""
    key, hostname, port = read_host_key(hostname, port)
    return add_host_key(key, hostname, port)
