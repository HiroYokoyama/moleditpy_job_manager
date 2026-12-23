"""High-level backend contract for Job Manager; no remote shell transport."""

import os
import uuid
from pathlib import Path
import importlib.util
import re
from importlib.metadata import PackageNotFoundError, version
from .job_server_client.connection import validate_server_url
from urllib.parse import quote

from .job_server_client.files import validate_path

#: Server states a reload does not take in: finished, or still being uploaded
#: by whoever is submitting it.
IMPORT_SKIPPED_STATES = frozenset({"DONE", "FAILED", "CANCELLED", "LOST", "UPLOADING"})

INSTALL_HINT = "Job Server support needs optional cryptography >=50.0.2. Install with: python -m pip install --upgrade 'cryptography>=50.0.2'"


#: What a submission fills in or changes on the job. Left out of the record
#: uploaded with it: the record is part of the submission's manifest, and the
#: same job submitted again -- a retry after a lost reply -- must send the same
#: manifest, or the server refuses it as a different request.
_SET_BY_SUBMITTING = (
    "server_job_id",
    "server_id",
    "owner_user_id",
    "execution_os",
    "last_server_state",
    "server_queue_ahead",
    "remote_job_id",
    "remote_dir",
    "command",
    "log_file",
    "state",
    "rc",
    "last_error",
    "submitted_at",
    "started_at",
    "finished_at",
    "updated_at",
)


def _as_submitted(job):
    """A copy of ``job`` as it stood before any submission touched it."""
    from .models import Job

    data = job.to_dict()
    for key in _SET_BY_SUBMITTING:
        data.pop(key, None)
    copy = Job.from_dict(data)
    copy.updated_at = 0.0
    return copy


def describe_unreachable(exc, url=""):
    """What a failed connection to a Job Server means, in words; None when
    ``exc`` is not a failure to reach it.

    ``urllib`` reports these as ``<urlopen error [Errno 11001] getaddrinfo
    failed>``, which says nothing about what to do. A ``.local`` name in
    particular is looked up by multicast on the local network, and on Windows
    that lookup drops out now and then while the server is fine.
    """
    import socket
    from urllib.error import HTTPError, URLError
    from urllib.parse import urlsplit

    if isinstance(exc, HTTPError) or not isinstance(exc, URLError):
        return None
    host = urlsplit(url).hostname or "the server"
    reason = exc.reason
    if isinstance(reason, socket.gaierror):
        text = f"Cannot find {host}: its name did not resolve."
        if host.endswith(".local"):
            text += (
                " .local names are looked up on the local network and drop out"
                " at times; a fixed IP address for the server avoids that."
            )
        return text + " Retrying."
    if isinstance(reason, ConnectionRefusedError):
        return f"{host} refused the connection: the server is not listening on that address."
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return f"{host} did not answer in time. Retrying."
    return f"Cannot reach {host}: {reason}"


def client_available():
    try:
        if importlib.util.find_spec("cryptography") is None:
            return False
        release = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", version("cryptography"))
        return bool(release and tuple(map(int, release.groups())) >= (50, 0, 2))
    except (PackageNotFoundError, ImportError, ValueError):
        return False


def require_client():
    if not client_available():
        raise ValueError(INSTALL_HINT)


def backend_for(host):
    return JobServerBackend(host)


def server_credentials(parent):
    from PySide6.QtWidgets import QDialog, QDialogButtonBox, QFormLayout, QLineEdit

    dialog = QDialog(parent)
    dialog.setWindowTitle("Sign in to Job Server")
    layout = QFormLayout(dialog)
    username, password = QLineEdit(dialog), QLineEdit(dialog)
    username.setObjectName("username")
    password.setObjectName("password")
    username.setMaxLength(64)
    password.setMaxLength(1024)
    password.setEchoMode(QLineEdit.EchoMode.Password)
    layout.addRow("Username", username)
    layout.addRow("Password", password)
    buttons = QDialogButtonBox(
        QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel, parent=dialog
    )
    accept = buttons.button(QDialogButtonBox.StandardButton.Ok)
    accept.setText("Sign in")

    def validate():
        accept.setEnabled(bool(username.text().strip() and password.text()))

    username.textChanged.connect(validate)
    password.textChanged.connect(validate)
    validate()
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addRow(buttons)
    username.setFocus()
    result = None
    if dialog.exec() == QDialog.DialogCode.Accepted:
        result = username.text().strip(), password.text()
    password.clear()
    dialog.deleteLater()
    return result


def fetch_ca_for_confirmation(url):
    """Download the public CA, with the fingerprint to show before anything is trusted."""
    from .job_server_client.trust import certificate_fingerprint, fetch_server_ca

    pem = fetch_server_ca(url)
    return pem, certificate_fingerprint(pem)


def confirm_ca_fingerprint(parent, fingerprint, destination):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QMessageBox

    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Warning)
    box.setWindowTitle("Trust local server CA")
    box.setText(
        "Compare this SHA-256 fingerprint with the one shown on the server PC.\n\n"
        f"{fingerprint}\n\n"
        "Trust this CA only if they match. If they differ, something else may be "
        "answering at this address.\n\n" + destination
    )
    box.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
    box.setDefaultButton(QMessageBox.StandardButton.No)
    confirmed = box.exec() == QMessageBox.StandardButton.Yes
    box.deleteLater()
    return confirmed


def install_server_ca(url, pem, fingerprint, directory, *, windows_store=None):
    from .job_server_client.client import JobServerClient
    from .job_server_client.files import atomic_write
    from .job_server_client.trust import (
        normalize_fingerprint,
        trust_windows_user_ca,
        validate_ca,
    )

    validate_ca(pem, fingerprint)
    path = Path(directory) / "identity" / "ca" / (normalize_fingerprint(fingerprint) + ".pem")
    atomic_write(path, pem)
    windows_store = os.name == "nt" if windows_store is None else windows_store
    if windows_store:
        try:
            trust_windows_user_ca(pem, fingerprint)
        except OSError as exc:
            raise RuntimeError(
                f"CA saved at {path}, but Windows trust registration failed: {exc}"
            ) from exc
        ca_file = ""
    else:
        ca_file = str(path)
    JobServerClient(url, ca_file=ca_file or None, timeout=5).request(
        "GET", "/health", authenticated=False
    )
    return {"ca_file": ca_file, "saved_ca": str(path)}


def _run_with_loading(parent, text, work, on_success, on_error, *, after_cancel=None):
    """Run ``work`` with a loading window over ``parent``.

    Signing in can take seconds -- a TLS handshake, the challenge, the
    server's password check -- and nothing on screen said anything was
    happening, so the button looked dead and was pressed again. Cancel stops
    the waiting, not the work: a device the server has already registered is
    still recorded through ``after_cancel``, so a second attempt does not
    register another one.
    """
    from PySide6.QtCore import QThreadPool
    from PySide6.QtWidgets import QWidget

    from .loading_dialog import close_loading_dialog, open_loading_dialog
    from .tasks import run_async

    state = {"cancelled": False, "dialog": None}

    def cancel():
        state["cancelled"] = True
        finish()

    def finish():
        dialog, state["dialog"] = state["dialog"], None
        if dialog is not None:
            close_loading_dialog(dialog)

    if isinstance(parent, QWidget):
        state["dialog"] = open_loading_dialog(parent, "Job Server", text, cancel)

    def succeeded(result):
        finish()
        if not state["cancelled"]:
            on_success(result)
        elif after_cancel is not None:
            after_cancel(result)

    def failed(message):
        finish()
        if not state["cancelled"]:
            on_error(message)

    run_async(
        QThreadPool.globalInstance(),
        work,
        on_success=succeeded,
        on_error=failed,
        owner=parent,
    )


def show_ca_registration(parent, url, ca_field):
    from PySide6.QtWidgets import QMessageBox
    from .store import default_data_dir

    try:
        require_client()
        url = validate_server_url(url)
    except ValueError as exc:
        QMessageBox.warning(parent, "Job Server", str(exc))
        return
    destination = (
        "This CA will be added to the current Windows user's trusted roots."
        if os.name == "nt"
        else "This CA will be saved for this Job Server connection."
    )

    def done(result):
        ca_field.setText(result["ca_file"])
        QMessageBox.information(
            parent,
            "Job Server",
            "CA trusted. You can now sign in.\nSaved CA: " + result["saved_ca"],
        )

    def warn(message):
        QMessageBox.warning(parent, "Job Server", message)

    def fetched(result):
        pem, fingerprint = result
        if not confirm_ca_fingerprint(parent, fingerprint, destination):
            return
        _run_with_loading(
            parent,
            "Trusting the server's CA...",
            lambda: install_server_ca(url, pem, fingerprint, default_data_dir()),
            done,
            warn,
            # Already trusted by then; the field must still name it.
            after_cancel=lambda result: ca_field.setText(result["ca_file"]),
        )

    _run_with_loading(
        parent,
        f"Fetching the CA certificate from {url}...",
        lambda: fetch_ca_for_confirmation(url),
        fetched,
        warn,
    )


#: Statuses with which a server refuses a device credential it no longer knows:
#: revoked, its account disabled or deleted, or the server set up again.
_REJECTED_STATUSES = {401, 403, 404}


def _credential_rejected(exc):
    from .job_server_client.client import ClientError

    if isinstance(exc, ClientError):
        return exc.status in _REJECTED_STATUSES
    return isinstance(exc, ValueError) and "Server identity" in str(exc)


def _device_id(path):
    """The device a credential file belongs to, or None when it cannot be read."""
    try:
        from .job_server_client.credentials import load_key

        return load_key(path)["device_id"]
    except Exception:
        return None


def _forget_credential(path):
    """Delete a replaced credential, but only one Job Manager created itself."""
    from .store import default_data_dir

    try:
        path = Path(path).resolve()
        if path.parent == (Path(default_data_dir()) / "identity").resolve():
            path.unlink(missing_ok=True)
    except OSError:
        pass


def show_sign_out(parent, url, key_field, ca_file, on_done=None, *, allow_lan_http=False):
    """Revoke this device on the server, then forget its credential here.

    The credential goes even when the server cannot be reached: signing out is
    what the user asked for, and an administrator can still revoke the device.
    """
    from PySide6.QtWidgets import QMessageBox

    text = key_field.text().strip()
    if not text:
        return
    if (
        QMessageBox.question(
            parent,
            "Job Server",
            "Sign out of this Job Server?\n\nThis device is revoked on the server and its "
            "credential deleted. Jobs on this host cannot be checked or fetched until you "
            "sign in again.",
        )
        != QMessageBox.StandardButton.Yes
    ):
        return
    path = Path(text).expanduser()

    def work():
        from .job_server_client.client import JobServerClient

        device = _device_id(path)
        if device is None:
            return False
        client = JobServerClient(
            validate_server_url(url, allow_lan_http),
            path,
            ca_file or None,
            allow_lan_http=allow_lan_http,
        )
        client.request("POST", f"/me/devices/{quote(device, safe='')}/revoke")
        return True

    def forget():
        _forget_credential(path)
        key_field.clear()
        if on_done:
            on_done()

    def done(revoked):
        forget()
        QMessageBox.information(
            parent,
            "Job Server",
            "Signed out. This device was revoked on the server."
            if revoked
            else "Signed out on this computer.",
        )

    def failed(message):
        forget()
        QMessageBox.warning(
            parent,
            "Job Server",
            f"Signed out on this computer, but the server could not be told:\n{message}\n\n"
            "An administrator can revoke this device in Users & Devices.",
        )

    _run_with_loading(
        parent, f"Signing out of {url}...", work, done, failed, after_cancel=lambda _=None: forget()
    )


def show_enrollment(
    parent, url, key_field, ca_file, on_done=None, *, allow_lan_http=False, again=False
):
    """Sign in with this host's device credential, or register a new one.

    ``again`` registers a new device with the username and password even when a
    credential exists, for a device the server has revoked or forgotten. The
    old credential is replaced only once the new one works, and the server is
    asked to revoke the old device, so nothing is left signed in by accident.
    A sign-in the server refuses offers the same, rather than leaving deleting
    and re-adding the host as the only way back.
    """
    from PySide6.QtWidgets import QMessageBox
    from .store import default_data_dir

    try:
        require_client()
        url = validate_server_url(url, allow_lan_http)
    except ValueError as exc:
        QMessageBox.warning(parent, "Job Server", str(exc))
        return
    text = key_field.text().strip()
    current = Path(text).expanduser() if text else None
    register = again or current is None or not current.exists()
    path = (
        Path(default_data_dir()) / "identity" / (str(uuid.uuid4()) + ".key")
        if again or current is None
        else current
    )
    previous = current if again and current is not None and current.exists() else None
    username = password = ""
    if register:
        credentials = server_credentials(parent)
        if credentials is None:
            return
        username, password = credentials
    state = {"rejected": False}

    def work():
        from .job_server_client.client import JobServerClient

        client = JobServerClient(url, path, ca_file or None, allow_lan_http=allow_lan_http)
        if not register:
            try:
                client.authenticate()
            except Exception as exc:
                state["rejected"] = _credential_rejected(exc)
                raise
            return client.request("GET", "/capabilities")
        client.enroll(username, password)
        old_device = _device_id(previous) if previous else None
        if old_device:
            try:
                client.request("POST", f"/me/devices/{quote(old_device, safe='')}/revoke")
            except Exception:
                pass  # Already revoked, or a server set up again: nothing to revoke.
        return client.request("GET", "/capabilities")

    def done(capabilities):
        recorded(capabilities)
        QMessageBox.information(
            parent,
            "Job Server",
            "Signed in again. This device is registered anew and the old credential was replaced."
            if again
            else "Device authenticated. Subsequent connections use this credential file.",
        )

    def recorded(capabilities):
        key_field.setText(str(path))
        if previous is not None and previous != path:
            _forget_credential(previous)
        if on_done:
            on_done(capabilities)

    def failed(message):
        if (
            state["rejected"]
            and QMessageBox.question(
                parent,
                "Job Server",
                f"The server no longer accepts this device's sign-in:\n{message}\n\n"
                "It may have been revoked, or the server set up again. Sign in again with "
                "your username and password?",
            )
            == QMessageBox.StandardButton.Yes
        ):
            show_enrollment(
                parent,
                url,
                key_field,
                ca_file,
                on_done,
                allow_lan_http=allow_lan_http,
                again=True,
            )
            return
        QMessageBox.warning(parent, "Job Server", message)

    _run_with_loading(
        parent,
        f"Registering this device with {url}..." if register else f"Signing in to {url}...",
        work,
        done,
        failed,
        after_cancel=recorded,
    )


class JobServerBackend:
    def __init__(self, host):
        require_client()
        from .job_server_client.client import JobServerClient

        self.host = host
        self.client = JobServerClient(
            validate_server_url(host.server_url, host.server_allow_lan_http),
            host.server_key_path,
            host.server_ca_file or None,
            host.server_id or None,
            reuse_auth=True,
            allow_lan_http=host.server_allow_lan_http,
        )

    def submit(self, preset, job, local_files, after_id=None):
        if (
            preset.modules
            or preset.extra_directives
            or preset.submit_options
            or preset.nodes != 1
            or preset.ntasks != 1
        ):
            raise ValueError(
                "Job Server does not accept HPC modules, directives, submit options, nodes or tasks"
            )
        if job.remote_dir_provided or job.remote_input or job.start_after or job.force_run:
            raise ValueError(
                "Job Server does not accept existing work directories, start times or force-run"
            )
        from .schedulers.base import parse_memory_mb

        if preset.walltime:
            parts = preset.walltime.split(":")
            if len(parts) != 3 or not all(part.isdecimal() for part in parts):
                raise ValueError("Use HH:MM:SS walltime")
            hours, minutes, seconds = map(int, parts)
        else:
            hours, minutes, seconds = 0, 0, 0
        memory = parse_memory_mb(preset.memory) if preset.memory else 512
        # "0" asks for no memory at all, for a job that only waits; anything
        # else that reads as zero is a typo.
        if memory <= 0 and not re.fullmatch(r"\s*0+(\.0+)?\s*[A-Za-z]*\s*", str(preset.memory)):
            raise ValueError("Invalid memory request")
        if preset.cpus_per_task < 0:
            raise ValueError("Invalid CPU request")
        names = [Path(path).name for path in local_files]
        if len(set(name.casefold() for name in names)) != len(names):
            raise ValueError("Input files must have distinct basenames")
        key = str(uuid.uuid5(uuid.NAMESPACE_URL, job.id))
        capabilities = self.client.request("GET", "/capabilities")
        features = set(capabilities.get("features") or ())
        if job.note and "job_notes" not in features:
            raise ValueError("This Job Server does not accept notes; update it to 1.8 or later")
        gpus = int(getattr(preset, "gpus", 0) or 0)
        if gpus < 0:
            raise ValueError("Invalid GPU request")
        if gpus and "gpus" not in features:
            raise ValueError("This Job Server does not reserve GPUs; update it to 1.10 or later")
        spec = {
            "name": job.name,
            # The job's own script is the only place a server host can set up its
            # environment, so its login commands run there, once for each job.
            "command": "\n".join(
                [*(self.host.login_commands or []), *preset.pre_commands, preset.command_template]
            ),
            "resources": {
                "cpus_per_task": preset.cpus_per_task,
                "memory_mb": memory,
                "walltime_seconds": hours * 3600 + minutes * 60 + seconds,
                # Only when asked for: a server older than 1.10 refuses the field.
                **({"gpus": gpus} if gpus else {}),
            },
            "fetch_globs": preset.fetch_globs,
            "auto_download": job.auto_download,
            "after_job": after_id,
            "chain_any": job.chain_any,
        }
        if job.note:
            # Only when there is one: a server older than 1.8 refuses the field.
            spec["note"] = job.note
        uploads = dict(zip(names, local_files))
        record_path = self._job_record_file(job, names)
        if record_path:
            from .job_metadata import METADATA_NAME

            uploads[METADATA_NAME] = record_path
        try:
            result = self.client.submit(spec, uploads, key)
        finally:
            if record_path:
                try:
                    os.unlink(record_path)
                except OSError:
                    pass
        job.server_job_id = result["id"]
        job.server_id = self.client.server_id
        job.owner_user_id = result["owner_id"]
        job.execution_os = capabilities["execution_os"]
        job.last_server_state = result["state"]
        job.remote_job_id = result["id"]
        job.remote_dir = result["id"]
        job.command = spec["command"]
        job.log_file = "job.log"
        import time

        job.submitted_at = time.time()
        job.touch(result["state"])
        return job

    def _job_record_file(self, job, names):
        """Job Manager's record of the job, as a file to upload with its inputs.

        The server keeps its own record beside it (``.moleditpy_server_job.json``);
        this one says what only the submitting side knows -- who submitted it
        from which machine, from which folder, with which settings. Skipped,
        never fatal, when an input already has the name.
        """
        import tempfile

        from . import PLUGIN_VERSION
        from .job_metadata import METADATA_NAME, build_record, dumps, history_entry

        if METADATA_NAME in names:
            return ""
        try:
            record = build_record(
                _as_submitted(job),
                self.host,
                plugin_version=PLUGIN_VERSION,
                history=[history_entry("submitted", stamped=False, note=job.note)],
                stable=True,
            )
            handle, path = tempfile.mkstemp(prefix="moleditpy_job_", suffix=".json")
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                stream.write(dumps(record))
            return path
        except (OSError, TypeError, ValueError):
            return ""

    def untracked(self, known, include_finished=False):
        """The server's unfinished jobs that are not in ``known`` (remote ids).

        A job submitted from the web page, or from another computer under
        the same account, is the server's alone: polling only asks about jobs
        already in the list. Finished jobs are left out on purpose -- nothing
        remembers that one was removed from the list, so taking in finished
        ones would bring back every job the user had cleared away.
        """
        from .models import Job

        records, offset = [], 0
        while True:
            page = self.client.request("GET", f"/jobs?limit=1000&offset={offset}")
            records.extend(page)
            if len(page) < 1000:
                break
            offset += len(page)
        wanted = [
            record
            for record in records
            if record["id"] not in known
            and (
                record["state"] != "UPLOADING"
                if include_finished
                else record["state"] not in IMPORT_SKIPPED_STATES
            )
        ]
        if not wanted:
            return []
        execution_os = self.client.request("GET", "/capabilities")["execution_os"]
        server_id = self.client.server_id
        result = []
        for record in wanted:
            spec = record.get("spec") or {}
            state = (
                "HELD"
                if record["state"] == "PENDING" and record.get("held") is True
                else record["state"]
            )
            ahead = record.get("queue_ahead")
            job = Job(
                # The same id in every Job Manager that takes it in, so two
                # windows importing one job merge it instead of listing it twice.
                id=uuid.uuid5(uuid.NAMESPACE_URL, f"{server_id}/{record['id']}").hex[:12],
                name=str(spec.get("name") or record["id"]),
                host_id=self.host.id,
                host_name=self.host.name,
                scheduler=self.host.scheduler,
                remote_dir=record["id"],
                remote_job_id=record["id"],
                server_job_id=record["id"],
                server_id=server_id,
                owner_user_id=record.get("owner_id", ""),
                execution_os=execution_os,
                last_server_state=record["state"],
                server_queue_ahead=(
                    ahead if isinstance(ahead, int) and not isinstance(ahead, bool) else -1
                ),
                command=str(spec.get("command") or ""),
                fetch_globs=list(spec.get("fetch_globs") or []),
                auto_download=bool(spec.get("auto_download", True)),
                chain_any=bool(spec.get("chain_any", False)),
                note=str(spec.get("note") or ""),
                log_file="job.log",
                state=state,
                submitted_at=float(record.get("created_at") or 0.0),
                started_at=float(record.get("started_at") or 0.0),
                finished_at=float(record.get("ended_at") or 0.0),
                rc=record.get("exit_code"),
            )
            result.append(job)
        return result

    def poll(self, jobs):
        from .models import STATE_LOST

        pending = {job.remote_job_id for job in jobs}
        records = {}
        offset = 0
        while pending:
            page = self.client.request("GET", f"/jobs?limit=1000&offset={offset}")
            for record in page:
                if record["id"] in pending:
                    records[record["id"]] = record
                    pending.remove(record["id"])
            if len(page) < 1000:
                break
            offset += len(page)
        result = {}
        for job in jobs:
            remote = records.get(job.remote_job_id)
            if remote is None:
                try:
                    remote = self.client.request("GET", "/jobs/" + job.remote_job_id)
                except RuntimeError as exc:
                    # A ClientError, told by its fields: importing the class
                    # needs the optional cryptography package.
                    code = (getattr(exc, "body", None) or {}).get("code")
                    if getattr(exc, "status", None) != 404 or code != "job_missing":
                        raise
                    # One job this account cannot see must not stop the others.
                    job.last_error = (
                        "The Job Server no longer shows this job to this account: it was "
                        "handed to another user or removed, or the sign-in has changed."
                    )
                    result[job.id] = STATE_LOST
                    continue
            job.rc = remote["exit_code"]
            job.last_error = remote.get("reason", "")
            spec = remote.get("spec") or {}
            if "note" in spec:
                # The server's copy wins: someone may have changed it there, or
                # in another Job Manager. An older server sends none; keep ours.
                note = str(spec["note"] or "")
                if note != job.note:
                    from .job_metadata import history_entry

                    entry = history_entry("note", note=note, source="Job Server")
                    job.note_history = [*(job.note_history or []), entry][-500:]
                job.note = note
            if "after_job" in spec:
                remote_after = str(spec.get("after_job") or "")
                job.chain_any = bool(spec.get("chain_any", False)) if remote_after else False
                if not remote_after:
                    job.after_job_id = ""
            job.last_server_state = remote["state"]
            state = (
                "HELD"
                if remote["state"] == "PENDING" and remote.get("held") is True
                else remote["state"]
            )
            ahead = remote.get("queue_ahead")
            # An older server sends nothing; bool is an int and is not a count.
            job.server_queue_ahead = (
                ahead if isinstance(ahead, int) and not isinstance(ahead, bool) else -1
            )
            result[job.id] = state
        return result

    def cancel(self, job):
        return self.client.request("POST", f"/jobs/{job.remote_job_id}/cancel")

    def _waiting_change(self, path, body):
        """POST a change to a waiting job; False when it has stopped waiting (409)."""
        from .job_server_client.client import ClientError

        try:
            self.client.request("POST", path, body)
        except ClientError as exc:
            if exc.status == 409:
                return False
            if exc.status == 404 and "/admin/" not in path and path.endswith("/hold"):
                body = exc.body if isinstance(exc.body, dict) else {}
                if body.get("code") == "job_missing":
                    raise ValueError(
                        "This job no longer exists on the Job Server, so it cannot be held there"
                    ) from exc
                raise ValueError(
                    "This Job Server is too old to hold jobs; update it to 0.13 or later"
                ) from exc
            if exc.status == 403:
                raise ValueError("Only a Job Server administrator can do this") from exc
            raise
        return True

    def hold(self, job, held):
        return self._waiting_change(f"/jobs/{job.remote_job_id}/hold", {"held": bool(held)})

    def force(self, job):
        return self._waiting_change(
            f"/admin/jobs/{job.remote_job_id}/force-run", {"force_run": True}
        )

    def set_priority(self, job, priority):
        return self._waiting_change(
            f"/admin/jobs/{job.remote_job_id}/priority", {"priority": int(priority)}
        )

    def set_note(self, job, note):
        from .job_server_client.client import ClientError

        try:
            self.client.request("POST", f"/jobs/{job.remote_job_id}/note", {"note": note})
        except ClientError as exc:
            if exc.status in (404, 405):
                if "job_notes" not in self._features():
                    raise ValueError(
                        "This Job Server does not accept notes; update it to 1.8 or later"
                    ) from exc
                raise ValueError(
                    "This job no longer exists on the Job Server, so its note cannot change there"
                ) from exc
            raise

    def set_dependency(self, job, after_server_job_id, chain_any=False):
        from .job_server_client.client import ClientError

        after_value = str(after_server_job_id or "").strip() or None
        body = {
            "after_job": after_value,
            "chain_any": bool(chain_any) if after_value else False,
        }
        try:
            self.client.request("POST", f"/jobs/{job.remote_job_id}/dependency", body)
        except ClientError as exc:
            if exc.status == 409:
                return False
            if exc.status in (404, 405):
                payload = exc.body if isinstance(exc.body, dict) else {}
                code = payload.get("code")
                if code == "job_missing":
                    raise ValueError(
                        "This job no longer exists on the Job Server, so its dependency cannot change"
                    ) from exc
                if code == "dependency_missing":
                    raise ValueError(
                        "The selected predecessor job was not found on the Job Server"
                    ) from exc
                if "edit_dependencies" not in self._features():
                    raise ValueError(
                        "This Job Server is too old to edit dependencies; update it to a newer release"
                    ) from exc
                raise ValueError(str(exc)) from exc
            if exc.status == 422:
                raise ValueError(str(exc)) from exc
            if exc.status == 403:
                raise ValueError(
                    "Only the job's owner or a Job Server administrator can change its dependency"
                ) from exc
            raise
        return True

    def _features(self):
        return set(self.client.request("GET", "/capabilities").get("features") or ())

    def tail(self, job, lines=100):
        info = self.client.request("GET", f"/jobs/{job.remote_job_id}/log?limit=1")
        offset = max(0, info.get("size", 0) - 1048576)
        result = self.client.request(
            "GET", f"/jobs/{job.remote_job_id}/log?offset={offset}&limit=1048576"
        )
        return "\n".join(result["text"].splitlines()[-lines:])

    def files(self, job):
        # Paths and sizes only: with digests the server reads every file of
        # the job first, which for a large or running job can outlast the
        # client's timeout. Downloads verify against their own X-SHA256.
        return self.client.request("GET", f"/jobs/{job.remote_job_id}/files?digest=0")

    def list_path(self, path, depth=1):
        from .server_files import list_path

        return list_path(self.client, path, depth)

    def stat_path(self, path, digest=True):
        from .server_files import stat_path

        return stat_path(self.client, path, digest)

    def download_paths(self, paths, local_dir, overwrite=False):
        from .server_files import download_paths

        return download_paths(self.client, paths, local_dir, overwrite)

    def tail_file(self, job, relative, lines=200):
        if relative in ("", "job.log"):
            return self.tail(job, lines)
        validate_path(relative)
        entry = next((item for item in self.files(job) if item["path"] == relative), None)
        if entry is None:
            raise ValueError("File is not in the server manifest")
        if not entry["size"]:
            return ""
        offset = max(0, entry["size"] - 1048576)
        data = self.client.request(
            "GET",
            f"/jobs/{job.remote_job_id}/files/" + quote(relative, safe="/"),
            headers={"Range": f"bytes={offset}-"},
            binary=True,
        )
        return "\n".join(data.decode("utf-8", errors="replace").splitlines()[-lines:])

    def fetch_file(self, job, relative, target):
        return self.client.download(job.remote_job_id, relative, target)

    def fetch(self, job, directory, patterns):
        from .job_metadata import is_metadata_name, local_name_for
        from .result_files import fetch_beside_input, matches_pattern

        directory = Path(directory)
        patterns = [pattern.strip() for pattern in patterns or [] if pattern.strip()]
        protected = {os.path.normcase(os.path.realpath(path)) for path in job.input_files if path}
        fetched = []
        for entry in self.files(job):
            relative = validate_path(entry["path"], readable=True)
            if is_metadata_name(relative) and "/" not in relative:
                # The records travel with every download, whatever the
                # patterns say, and are never counted as results.
                try:
                    self.fetch_file(job, relative, directory / local_name_for(job, relative))
                except Exception:  # noqa: BLE001 - an older server may refuse it
                    pass
                continue
            if not patterns or any(matches_pattern(relative, pattern) for pattern in patterns):
                target = directory / relative
                if not target.resolve().is_relative_to(directory.resolve()):
                    raise ValueError("Result escapes download directory")
                if os.path.normcase(os.path.realpath(target)) in protected:
                    fetched.append(
                        fetch_beside_input(
                            job,
                            str(target),
                            protected,
                            lambda path, name=relative: self.fetch_file(job, name, path),
                        )
                    )
                    continue
                self.fetch_file(job, relative, target)
                fetched.append(str(target))
        return fetched
