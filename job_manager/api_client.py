"""A client for the local job API -- and a command line built on it.

Standard library only, and it imports nothing from the rest of this package on
purpose: the intended use is a *different* program submitting work, so this
file has to be usable by copying it next to that program. Nothing here needs
MoleditPy installed, or Qt, or the plugin itself.

    from job_manager.api_client import JobManagerClient

    client = JobManagerClient()           # finds the running MoleditPy itself
    job = client.submit(host="mycluster", files=["h2o.inp"],
                        command="/opt/orca/orca {input} > {stem}.out")
    final = client.wait(job["id"])        # blocks until the queue is done
    client.download(final["id"], wait=True)

Several files go up with one job, in the order given, so ``{1}`` ``{2}`` ...
name them as listed (``{input}`` is ``{1}``)::

    client.submit(host="mycluster", files=["opt.inp", "guess.gbw"],
                  command="prog {1} --restart {2}")

From a shell:

    python -m job_manager.api_client submit --host mycluster \\
        --command "/opt/orca/orca {input} > {stem}.out" h2o.inp
    python -m job_manager.api_client wait <job id> --download

Installed, the same command line is ``moleditpy-job`` (pip) and
``moleditpy -r job_manager COMMAND`` (the plugin, MoleditPy 5.3+), whose
``__main__`` hands a command here before Qt is loaded.

See docs/API.md for every field and every route.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Sequence

#: Same override the plugin honours, so a test run or a second profile is
#: found by pointing both at one directory.
DATA_DIR_ENV = "MOLEDITPY_JOB_MANAGER_DIR"
#: Set either of these and no discovery happens at all -- for a caller that
#: knows where the API is and does not want a file lookup.
URL_ENV = "MOLEDITPY_JOB_API_URL"
TOKEN_ENV = "MOLEDITPY_JOB_API_TOKEN"

ENDPOINT_FILENAME = "api.json"
TOKEN_FILENAME = "api_token"

#: Longer than the server's worst case, so its own answer arrives rather than
#: this side giving up first: up to 30 s for the GUI thread to take a request,
#: then up to 120 s for a host to answer.
DEFAULT_TIMEOUT = 160.0
#: The server holds a fetch by path for up to 1800 s, after the same 30 s.
DOWNLOAD_TIMEOUT = 1840.0
#: Terminal states, repeated here rather than imported: this file is meant to
#: be copyable, and a client that has to import the plugin to know a job has
#: finished is not.
TERMINAL_STATES = frozenset({"DONE", "FAILED", "CANCELLED", "LOST"})


#: Never through a proxy. urllib takes HTTP_PROXY from the environment and, off
#: Windows and macOS, bypasses it for loopback only when NO_PROXY says so -- so
#: on a machine with a proxy set every request, bearer token included, was
#: handed to the proxy, which cannot reach this machine's 127.0.0.1 anyway.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class JobApiError(RuntimeError):
    """The API refused the request, or could not be reached."""

    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = int(status)


def default_data_dir() -> str:
    return os.environ.get(DATA_DIR_ENV) or os.path.join(
        os.path.expanduser("~"), ".moleditpy", "job_manager"
    )


def discover(directory: str = "") -> Dict[str, Any]:
    """Where the API is listening, from the file the server writes.

    Absent means the API is not running (the server deletes it when it stops),
    which is a different problem from a refused connection and is worth saying
    so plainly.
    """
    directory = directory or default_data_dir()
    path = os.path.join(directory, ENDPOINT_FILENAME)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError as exc:
        raise JobApiError(
            f"The Job Manager API is not running: no {path}. Switch it on under "
            f"Extensions > Job Manager > Local API... in MoleditPy, or "
            f"Settings... > Local API... in the standalone Job Manager."
        ) from exc
    except (OSError, ValueError) as exc:
        raise JobApiError(f"Could not read {path}: {exc}") from exc
    url = str(data.get("url") or "")
    if not url:
        raise JobApiError(f"{path} names no url")
    pid = data.get("pid")
    if isinstance(pid, int) and not isinstance(pid, bool) and not _process_exists(pid):
        # Left by a crash: whatever listens on that port now is not Job
        # Manager, and must not be sent the token.
        raise JobApiError(
            f"The Job Manager API is not running: {path} was left by a process "
            f"that has exited. Start MoleditPy (or the standalone Job Manager) again."
        )
    # The token goes to whatever this file names, so what it names is checked.
    # The server only ever writes a loopback url -- the bind address is not
    # configurable -- so anything else means the file is not the one the server
    # wrote, and sending the secret there is the one mistake worth refusing.
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise JobApiError(
            f"{path} points at {host or 'nothing'}, which is not this machine. "
            f"The API only ever listens on 127.0.0.1; delete the file and let "
            f"MoleditPy write it again."
        )
    return data


def _process_exists(pid: int) -> bool:
    """False only when no process with ``pid`` exists; unknown counts as running."""
    if pid <= 0:
        return False
    if os.name != "posix":
        # os.kill on Windows terminates the process rather than probing it.
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


class JobManagerClient:
    """Talks to one running Job Manager."""

    def __init__(
        self,
        url: str = "",
        token: str = "",
        directory: str = "",
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        url = url or os.environ.get(URL_ENV, "")
        token = token or os.environ.get(TOKEN_ENV, "")
        if not url or not token:
            found = discover(directory)
            url = url or str(found.get("url", ""))
            token = token or str(found.get("token", ""))
        self.url = url.rstrip("/")
        self.token = token
        self.timeout = float(timeout)

    # --- transport ----------------------------------------------------------

    def request(
        self,
        method: str,
        path: str,
        body: Optional[Dict[str, Any]] = None,
        query: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        url = f"{self.url}/{path.lstrip('/')}"
        if query:
            from urllib.parse import urlencode

            pairs = {k: v for k, v in query.items() if v not in (None, "")}
            if pairs:
                url = f"{url}?{urlencode(pairs)}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(url, data=data, method=method.upper())
        request.add_header("Authorization", f"Bearer {self.token}")
        request.add_header("Content-Type", "application/json")
        try:
            with _OPENER.open(request, timeout=timeout or self.timeout) as reply:
                return self._decode(reply.read())
        except urllib.error.HTTPError as exc:
            payload = self._decode(exc.read(), quiet=True)
            raise JobApiError(payload.get("error") or exc.reason, exc.code) from exc
        except urllib.error.URLError as exc:
            raise JobApiError(
                f"Could not reach the Job Manager API at {self.url}: {exc.reason}. "
                f"Is Job Manager still running?"
            ) from exc
        except (OSError, http.client.HTTPException) as exc:
            # A timeout or a dropped connection while waiting for the answer is
            # not wrapped in URLError by urllib.
            raise JobApiError(
                f"No answer from the Job Manager API at {self.url}: "
                f"{exc or type(exc).__name__}. Is Job Manager still running?"
            ) from exc

    @staticmethod
    def _decode(raw: bytes, quiet: bool = False) -> Dict[str, Any]:
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            if quiet:
                return {}
            raise JobApiError(f"The API answered with something that is not JSON: {exc}") from exc
        return value if isinstance(value, dict) else {"result": value}

    # --- routes -------------------------------------------------------------

    def ping(self) -> Dict[str, Any]:
        return self.request("GET", "ping")

    def hosts(self) -> List[Dict[str, Any]]:
        return list(self.request("GET", "hosts").get("hosts", []))

    def presets(self, host: str = "") -> List[Dict[str, Any]]:
        return list(self.request("GET", "presets", query={"host": host}).get("presets", []))

    def jobs(
        self,
        state: str = "",
        host: str = "",
        name: str = "",
        limit: int = 0,
    ) -> List[Dict[str, Any]]:
        query = {"state": state, "host": host, "name": name, "limit": limit or ""}
        return list(self.request("GET", "jobs", query=query).get("jobs", []))

    def job(self, job_id: str) -> Dict[str, Any]:
        return self.request("GET", f"jobs/{job_id}").get("job", {})

    def submit(self, **fields: Any) -> Dict[str, Any]:
        """Submit a job. ``host`` plus ``command`` or ``preset`` are required.

        Returns the job record straight away: submission itself runs in the
        background, so the record comes back UPLOADING and reaches the queue a
        moment later. :meth:`wait` is how a script waits for the rest.
        """
        files = fields.get("files")
        if isinstance(files, str):
            fields["files"] = [files]
        if fields.get("files"):
            # The server reads them off this machine's disk; a relative path
            # would be resolved against MoleditPy's working directory.
            fields["files"] = [os.path.abspath(os.path.expanduser(p)) for p in fields["files"]]
        return self.request("POST", "jobs", body=fields).get("job", {})

    def cancel(self, job_id: str, release_dependents: bool = True) -> Dict[str, Any]:
        return self.request(
            "POST",
            f"jobs/{job_id}/cancel",
            body={"release_dependents": bool(release_dependents)},
        )

    def download(
        self,
        job_id: str,
        into: str = "",
        names: Optional[Sequence[str]] = None,
        wait: bool = False,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {"wait": bool(wait)}
        if into:
            body["into"] = os.path.abspath(os.path.expanduser(into))
        if names:
            body["names"] = list(names)
        if wait and timeout is None:
            timeout = DOWNLOAD_TIMEOUT
        return self.request("POST", f"jobs/{job_id}/download", body=body, timeout=timeout)

    def log(self, job_id: str, lines: int = 200, file: str = "") -> str:
        reply = self.request("GET", f"jobs/{job_id}/log", query={"lines": lines, "file": file})
        return str(reply.get("text", ""))

    def files(self, job_id: str) -> List[str]:
        return list(self.request("GET", f"jobs/{job_id}/files").get("files", []))

    def forget(self, job_id: str) -> Dict[str, Any]:
        return self.request("DELETE", f"jobs/{job_id}")

    def set_priority(self, job_id: str, priority: int) -> Dict[str, Any]:
        """Set a waiting helper-queue job's priority (-1000 to 1000; higher runs first)."""
        return self.request("POST", f"jobs/{job_id}/priority", body={"priority": priority})

    def set_dependency(
        self, job_id: str, after_job: str = "", chain_any: bool = False
    ) -> Dict[str, Any]:
        """Change or clear a waiting Job Server job's After job ("" clears it)."""
        return self.request(
            "POST",
            f"jobs/{job_id}/dependency",
            body={"after_job": after_job or None, "chain_any": bool(chain_any)},
        )

    def set_note(self, job_id: str, note: str) -> Dict[str, Any]:
        """Replace a job's note (up to 2000 characters; "" clears it), in any state."""
        return self.request("POST", f"jobs/{job_id}/note", body={"note": note})

    def hold(self, job_id: str) -> Dict[str, Any]:
        """Hold a waiting helper job without changing its dependencies."""
        return self.request("POST", f"jobs/{job_id}/hold", body={})

    def release(self, job_id: str) -> Dict[str, Any]:
        """Release only a manual hold; After conditions remain in effect."""
        return self.request("POST", f"jobs/{job_id}/release", body={})

    def force(self, job_id: str) -> Dict[str, Any]:
        """Start a job waiting in a helper queue now, ahead of the rest."""
        return self.request("POST", f"jobs/{job_id}/force", body={})

    def recheck(self, job_id: str) -> Dict[str, Any]:
        """Look again at a LOST job; the reply says what was found and its state now."""
        return self.request("POST", f"jobs/{job_id}/recheck", body={})

    # --- the host itself ----------------------------------------------------

    @staticmethod
    def _host_path(host: str, action: str) -> str:
        from urllib.parse import quote

        return f"hosts/{quote(str(host), safe='')}/{action}"

    def configure_queue(self, host: str, **changes: Any) -> Dict[str, Any]:
        """Set paused and/or helper resource limits on a host."""
        return self.request("POST", self._host_path(host, "queue"), body=changes)

    def host_status(self, host: str, stats: bool = True) -> Dict[str, Any]:
        """Cores, load, memory, and on a helper queue what runs and what waits."""
        query = {} if stats else {"stats": "0"}
        return self.request("GET", self._host_path(host, "status"), query=query)

    def host_files(self, host: str, path: str, depth: int = 1) -> List[str]:
        """Names under a directory on the host; sub-directories end in ``/``."""
        reply = self.request(
            "GET", self._host_path(host, "files"), query={"path": path, "depth": depth}
        )
        return list(reply.get("entries", []))

    def host_file(self, host: str, path: str, sha256: bool = True) -> Dict[str, Any]:
        """``exists``, ``type``, and for a file ``size`` and ``sha256``."""
        query = {"path": path} if sha256 else {"path": path, "hash": "0"}
        return self.request("GET", self._host_path(host, "file"), query=query)

    def host_download(
        self,
        host: str,
        paths: Sequence[str],
        into: str = "",
        overwrite: bool = False,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Fetch files by path from anywhere on the host.

        ``files`` in the reply is where each one landed; ``skipped`` says why
        any did not, a local file that is already there among them unless
        ``overwrite`` is set.
        """
        if isinstance(paths, str):
            paths = [paths]
        body: Dict[str, Any] = {"paths": list(paths), "overwrite": bool(overwrite)}
        if into:
            body["into"] = os.path.abspath(os.path.expanduser(into))
        return self.request(
            "POST",
            self._host_path(host, "download"),
            body=body,
            timeout=timeout or DOWNLOAD_TIMEOUT,
        )

    # --- convenience --------------------------------------------------------

    def wait(
        self,
        job_id: str,
        interval: float = 10.0,
        timeout: float = 0.0,
        on_state: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Block until the job reaches a terminal state; returns the record.

        ``interval`` is how often *this* asks MoleditPy, which is a local
        question -- it does not make the plugin poll the cluster any faster
        than its own poll interval, so a small number here costs nothing on the
        cluster. ``timeout`` of 0 waits indefinitely.
        """
        deadline = time.monotonic() + timeout if timeout else 0.0
        previous = ""
        while True:
            job = self.job(job_id)
            state = str(job.get("state", ""))
            if on_state is not None and state != previous:
                on_state(job)
            previous = state
            if state in TERMINAL_STATES:
                return job
            if deadline and time.monotonic() > deadline:
                raise JobApiError(f"Timed out waiting for job {job_id} (still {state})")
            time.sleep(max(0.5, float(interval)))


# --- command line -----------------------------------------------------------


def _print(value: Any) -> None:
    print(json.dumps(value, indent=2, default=str))


def _job_line(job: Dict[str, Any]) -> str:
    return "{id}  {state:<11} {host_name:<16} {name}".format(
        id=job.get("id", ""),
        state=job.get("state", ""),
        host_name=job.get("host_name", ""),
        name=job.get("name", ""),
    )


def build_parser(prog: str = "moleditpy-job") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Submit to, and read, a running MoleditPy Job Manager.",
    )
    parser.add_argument("--url", default="", help="API base URL (default: discovered)")
    parser.add_argument("--token", default="", help="API token (default: discovered)")
    parser.add_argument("--json", action="store_true", help="Print raw JSON, not a summary")
    # Not dest="command": `submit --command` would overwrite it, and the
    # dispatch below then matched nothing while still reporting success.
    sub = parser.add_subparsers(dest="subcommand", required=True)

    sub.add_parser("ping", help="Check that the API is answering")
    sub.add_parser("hosts", help="List configured hosts")

    presets = sub.add_parser("presets", help="List saved submit presets")
    presets.add_argument("--host", default="", help="Only this host's presets")

    jobs = sub.add_parser("jobs", help="List tracked jobs")
    jobs.add_argument("--state", default="", help="A state, or ACTIVE / TERMINAL")
    jobs.add_argument("--host", default="")
    jobs.add_argument("--name", default="", help="Substring of the job name")
    jobs.add_argument("--limit", type=int, default=0)

    show = sub.add_parser("job", help="Show one job")
    show.add_argument("job_id")

    submit = sub.add_parser("submit", help="Submit a job")
    submit.add_argument(
        "files",
        nargs="*",
        help="Input files to upload, all with one job and in this order: "
        "{1} {2} ... name them as listed, {input} is the first",
    )
    submit.add_argument("--host", required=True, help="Host name or id")
    submit.add_argument("--command", default="", help="Command line, e.g. 'prog {input}'")
    submit.add_argument("--preset", default="", help="A saved preset on that host")
    submit.add_argument("--name", default="", help="Job name (default: the input's)")
    submit.add_argument(
        "--note", default="", help="Free text kept with the job; a Job Server shows it too"
    )
    submit.add_argument("--queue", default="")
    submit.add_argument(
        "--priority",
        type=int,
        default=None,
        help="Helper queue priority, -1000 to 1000; higher runs first",
    )
    submit.add_argument("--account", default="")
    submit.add_argument("--walltime", default="")
    submit.add_argument("--nodes", type=int)
    submit.add_argument("--ntasks", type=int)
    submit.add_argument("--cpus", type=int, dest="cpus_per_task")
    submit.add_argument("--memory", default="", help="e.g. 16GB")
    submit.add_argument("--gpus", type=int, help="NVIDIA GPUs to reserve (0 for none)")
    submit.add_argument("--module", action="append", default=[], dest="modules")
    submit.add_argument("--pre", action="append", default=[], dest="pre_commands")
    submit.add_argument("--fetch", action="append", default=[], dest="fetch_globs")
    submit.add_argument(
        "--submit-options",
        default="",
        dest="submit_options",
        help="Arguments for sbatch/qsub; use --submit-options='-W group_list=g'",
    )
    submit.add_argument("--remote-dir", default="", help="Run in a directory already on the host")
    submit.add_argument("--remote-input", default="", help="Input inside --remote-dir")
    submit.add_argument("--after", default="", dest="after_job", help="Chain behind this job id")
    submit.add_argument("--relay-source-dir", default="")
    submit.add_argument("--relay-file", action="append", default=[], dest="relay_filenames")
    submit.add_argument("--extra-directive", action="append", default=[], dest="extra_directives")
    submit.add_argument("--chain-any", action="store_true", help="Chain on ending, not succeeding")
    submit.add_argument("--start-after", default="", help="Epoch second or 2026-01-31T18:30")
    submit.add_argument("--no-auto-download", action="store_true")
    submit.add_argument(
        "--force",
        action="store_true",
        dest="force_run",
        help="Start it now, ahead of the helper queue (hosts with no scheduler)",
    )
    submit.add_argument(
        "--force-after-previous",
        action="store_true",
        help="With --force, wait until the previous forced job ends on this host",
    )
    submit.add_argument("--wait", action="store_true", help="Block until the job finishes")

    cancel = sub.add_parser("cancel", help="Cancel a running job")
    cancel.add_argument("job_id")
    cancel.add_argument("--strand-dependents", action="store_true")

    download = sub.add_parser("download", help="Fetch a job's results")
    download.add_argument("job_id")
    download.add_argument("--into", default="")
    download.add_argument("--name", action="append", default=[], dest="names")
    download.add_argument("--no-wait", action="store_true")

    log = sub.add_parser("log", help="Tail a job's log")
    log.add_argument("job_id")
    log.add_argument("--lines", type=int, default=200)
    log.add_argument("--file", default="", help="Another file in the job directory")

    listing = sub.add_parser("files", help="List a job's remote files")
    listing.add_argument("job_id")

    wait = sub.add_parser("wait", help="Block until a job finishes")
    wait.add_argument("job_id")
    wait.add_argument("--interval", type=float, default=10.0)
    wait.add_argument("--timeout", type=float, default=0.0)
    wait.add_argument("--download", action="store_true", help="Fetch the results afterwards")

    forget = sub.add_parser("forget", help="Stop tracking a finished job")
    forget.add_argument("job_id")

    for action in ("hold", "release"):
        action_parser = sub.add_parser(
            action,
            help="Hold a waiting job"
            if action == "hold"
            else "Release a manual hold (preserve After)",
        )
        action_parser.add_argument("job_id")
    force = sub.add_parser(
        "force", help="Start a waiting helper or Job Server job now, past the queue"
    )
    force.add_argument("job_id")
    priority = sub.add_parser("priority", help="Set a waiting helper or Job Server job's priority")
    priority.add_argument("job_id")
    priority.add_argument("priority", type=int)

    dep = sub.add_parser(
        "after", help='Change or clear a waiting Job Server job\'s After job (omit or "" clears it)'
    )
    dep.add_argument("job_id")
    dep.add_argument("after_job", nargs="?", default="")
    dep.add_argument(
        "--chain-any",
        action="store_true",
        help="Run even if the earlier job fails or is cancelled",
    )

    note = sub.add_parser("note", help='Replace a job\'s note ("" clears it)')
    note.add_argument("job_id")
    note.add_argument("text")

    recheck = sub.add_parser("recheck", help="Look again at a LOST job")
    recheck.add_argument("job_id")

    queue = sub.add_parser("host-queue", help="Pause/resume the helper queue or change its limits")
    queue.add_argument("host")
    mode = queue.add_mutually_exclusive_group()
    mode.add_argument("--pause", action="store_const", const=True, default=None, dest="paused")
    mode.add_argument("--resume", action="store_const", const=False, dest="paused")
    queue.add_argument("--max-concurrent", type=int)
    queue.add_argument("--cores", type=int, dest="runner_cores")
    queue.add_argument("--memory-mb", type=int, dest="runner_memory_mb")
    queue.add_argument("--gpus", type=int, dest="runner_gpus")

    status = sub.add_parser("host-status", help="Load, memory and the queue on a host")
    status.add_argument("host")
    status.add_argument("--no-stats", action="store_true", help="Only the queue")

    host_ls = sub.add_parser("host-ls", help="List a directory on a host")
    host_ls.add_argument("host")
    host_ls.add_argument("path")
    host_ls.add_argument("--depth", type=int, default=1)

    host_stat = sub.add_parser("host-stat", help="Size and sha256 of a file on a host")
    host_stat.add_argument("host")
    host_stat.add_argument("path")
    host_stat.add_argument("--no-hash", action="store_true")

    host_get = sub.add_parser("host-get", help="Download files from a host by path")
    host_get.add_argument("host")
    host_get.add_argument("paths", nargs="+")
    host_get.add_argument("--into", default="")
    host_get.add_argument("--overwrite", action="store_true")

    return parser


def _submit_fields(args: argparse.Namespace) -> Dict[str, Any]:
    fields: Dict[str, Any] = {"host": args.host, "files": list(args.files)}
    for key in (
        "command",
        "preset",
        "name",
        "note",
        "queue",
        "account",
        "walltime",
        "memory",
        "submit_options",
        "relay_source_dir",
    ):
        if getattr(args, key, ""):
            fields[key] = getattr(args, key)
    for key in ("nodes", "ntasks", "cpus_per_task", "gpus", "priority"):
        if getattr(args, key, None) is not None:
            fields[key] = getattr(args, key)
    for key in ("modules", "pre_commands", "fetch_globs", "extra_directives", "relay_filenames"):
        if getattr(args, key, None):
            fields[key] = list(getattr(args, key))
    if args.remote_dir:
        fields["remote_dir"] = args.remote_dir
    if args.remote_input:
        fields["remote_input"] = args.remote_input
    if args.after_job:
        fields["after_job"] = args.after_job
    if args.chain_any:
        fields["chain_any"] = True
    if args.start_after:
        # A bare number is an epoch second; anything else is a local time the
        # server parses. Sending the string either way would make "1800" a date.
        try:
            fields["start_after"] = float(args.start_after)
        except ValueError:
            fields["start_after"] = args.start_after
    if args.no_auto_download:
        fields["auto_download"] = False
    if args.force_run:
        fields["force_run"] = True
    if args.force_after_previous:
        fields["force_after_previous"] = True
    return fields


def main(argv: Optional[Sequence[str]] = None, prog: str = "moleditpy-job") -> int:
    args = build_parser(prog).parse_args(argv)
    try:
        client = JobManagerClient(url=args.url, token=args.token)
        return _run(client, args)
    except JobApiError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:  # pragma: no cover - interactive only
        return 130


def _run(client: JobManagerClient, args: argparse.Namespace) -> int:
    raw = bool(args.json)
    if args.subcommand == "ping":
        _print(client.ping())
    elif args.subcommand == "hosts":
        found = client.hosts()
        if raw:
            _print(found)
        else:
            for host in found:
                mark = "" if host["enabled"] else "  (disabled)"
                print(
                    f"{host['id']}  {host['name']:<20} {host['target']:<28} "
                    f"{host['scheduler']}{mark}"
                )
    elif args.subcommand == "presets":
        found = client.presets(args.host)
        if raw:
            _print(found)
        else:
            for preset in found:
                print(f"{preset['id']}  {preset['name']:<20} {preset['command']}")
    elif args.subcommand == "jobs":
        found = client.jobs(args.state, args.host, args.name, args.limit)
        _print(found) if raw else [print(_job_line(job)) for job in found]
    elif args.subcommand == "job":
        _print(client.job(args.job_id))
    elif args.subcommand == "submit":
        job = client.submit(**_submit_fields(args))
        if raw:
            _print(job)
        else:
            print(_job_line(job))
        if args.wait:
            return _wait(client, job.get("id", ""), 10.0, 0.0, download=True, raw=raw)
    elif args.subcommand == "cancel":
        _print(client.cancel(args.job_id, release_dependents=not args.strand_dependents))
    elif args.subcommand == "download":
        reply = client.download(
            args.job_id, into=args.into, names=args.names, wait=not args.no_wait
        )
        _print(reply) if raw else [print(path) for path in reply.get("files", [])]
    elif args.subcommand == "log":
        print(client.log(args.job_id, args.lines, args.file))
    elif args.subcommand == "files":
        found = client.files(args.job_id)
        _print(found) if raw else [print(name) for name in found]
    elif args.subcommand == "wait":
        return _wait(client, args.job_id, args.interval, args.timeout, args.download, raw)
    elif args.subcommand == "forget":
        _print(client.forget(args.job_id))
    elif args.subcommand == "force":
        reply = client.force(args.job_id)
        _print(reply) if raw else print(_job_line(reply.get("job", {})))
    elif args.subcommand in ("hold", "release"):
        _print(getattr(client, args.subcommand)(args.job_id))
    elif args.subcommand == "priority":
        _print(client.set_priority(args.job_id, args.priority))
    elif args.subcommand == "after":
        reply = client.set_dependency(args.job_id, args.after_job, chain_any=args.chain_any)
        if raw:
            _print(reply)
        else:
            print(_job_line(reply.get("job", {})))
    elif args.subcommand == "note":
        reply = client.set_note(args.job_id, args.text)
        if raw:
            _print(reply)
        else:
            print(_job_line(reply.get("job", {})))
    elif args.subcommand == "recheck":
        reply = client.recheck(args.job_id)
        if raw:
            _print(reply)
        else:
            print(f"{reply.get('previous_state')} -> {reply.get('state')}")
            print(f"exit-code file: {reply.get('sentinel')}")
            if reply.get("runner_status"):
                print(f"helper's record: {reply.get('runner_status')}")
    elif args.subcommand == "host-queue":
        changes = {
            key: getattr(args, key)
            for key in (
                "paused",
                "max_concurrent",
                "runner_cores",
                "runner_memory_mb",
                "runner_gpus",
            )
            if getattr(args, key) is not None
        }
        _print(client.configure_queue(args.host, **changes))
    elif args.subcommand == "host-status":
        _print(client.host_status(args.host, stats=not args.no_stats))
    elif args.subcommand == "host-ls":
        found = client.host_files(args.host, args.path, args.depth)
        _print(found) if raw else [print(name) for name in found]
    elif args.subcommand == "host-stat":
        _print(client.host_file(args.host, args.path, sha256=not args.no_hash))
    elif args.subcommand == "host-get":
        reply = client.host_download(
            args.host, args.paths, into=args.into, overwrite=args.overwrite
        )
        if raw:
            _print(reply)
        else:
            for path in reply.get("files", []):
                print(path)
            for skipped in reply.get("skipped", []):
                print(f"skipped {skipped['path']}: {skipped['reason']}", file=sys.stderr)
        return 0 if not reply.get("skipped") else 2
    return 0


def _wait(
    client: JobManagerClient,
    job_id: str,
    interval: float,
    timeout: float,
    download: bool,
    raw: bool,
) -> int:
    def announce(job: Dict[str, Any]) -> None:
        if not raw:
            print(f"{job.get('state', '')}: {job.get('name', '')}", file=sys.stderr)

    job = client.wait(job_id, interval=interval, timeout=timeout, on_state=announce)
    if download and not job.get("downloaded"):
        try:
            reply = client.download(job_id, wait=True)
            job = reply.get("job", job)
        except JobApiError as exc:
            print(f"warning: the results were not downloaded: {exc}", file=sys.stderr)
    if raw:
        _print(job)
    else:
        for path in job.get("downloaded_files", []):
            print(path)
    # A job that failed on the cluster is a failed command here too, so a shell
    # script can chain on it without parsing the JSON.
    return 0 if job.get("state") == "DONE" else 2


if __name__ == "__main__":  # pragma: no cover - the entry point
    sys.exit(main())
