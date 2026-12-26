"""Job Manager - submit calculations to remote clusters and track them.

Bridges the gap between the input generators and the result analyzers: upload
an input over SSH, submit it to SLURM/PBS/SGE (or plain nohup), poll the queue
on a deliberately slow timer, fetch the outputs when the job ends, and hand the
result to whichever plugin already claims that file type.

Job state lives in ``~/.moleditpy/job_manager/`` -- outside the plugin folder,
which the Plugin Installer replaces wholesale on update -- so tracked jobs
survive updates, restarts and "Reset All Settings".
"""

from __future__ import annotations

import importlib
import logging
from typing import Any, Optional

PLUGIN_NAME = "Job Manager"
PLUGIN_VERSION = "3.24.8"
PLUGIN_AUTHOR = "HiroYokoyama"

PLUGIN_DESCRIPTION = "Submit calculations to remote HPC clusters over SSH, track queue status, and fetch results back into MoleditPy. Ready-made command lines for ORCA, Gaussian, CP2K, GAMESS, MOPAC, NWChem, Psi4, PySCF, Quantum ESPRESSO, VASP and xTB; job lists save as SQLite .pmejdb or legacy .pmejbs and export to CSV and reopen by drag and drop. Runs on this machine too, with no SSH; chains jobs with each scheduler's own dependency flag; and can hold a job until a chosen time. Installing paramiko adds a backend that keeps one SSH session open and can log in with a password. Optional cryptography adds authenticated Job Server destinations on localhost, private LANs or Tailscale."
PLUGIN_CATEGORY = "Utility"
PLUGIN_TAGS = ["Utility"]
# The default OpenSSH backend needs nothing beyond the host app, so nothing
# here is required to submit a job.
PLUGIN_DEPENDENCIES = []
#: Unlocks the paramiko backend. It authenticates with a key, an agent or a
#: password -- not passwords only -- and it is the one backend that keeps a
#: single SSH session open rather than starting a new ssh process per command,
#: which is what makes the live host panel cheap to sample.
#: Optional rather than required because the default OpenSSH backend covers
#: key and agent authentication with nothing installed, and the Plugin
#: Installer lists an optional dependency without ever blocking an install.
PLUGIN_OPTIONAL_DEPENDENCIES = ["paramiko", "cryptography"]
PLUGIN_SUPPORTED_MOLEDITPY_VERSION = ">=5.0.0, <6.0.0"
PLUGIN_SUPPORTED_OS = ["Windows", "macOS", "Linux", "WSL"]

WINDOW_KEY = "job_monitor"
#: Registered separately from WINDOW_KEY so opening it standalone (Extensions >
#: Job Manager > Host Monitor) never has to build the job monitor first.
HOST_MONITOR_WINDOW_KEY = "job_manager_host_monitor"

#: Where a load keeps its `stop_api`; read by loads from before 2.0. See `_retire_previous_load`.
API_TEARDOWN_KEY = "api_teardown"

#: Where a load keeps `shutdown`, for the next load to call. See `_retire_previous_load`.
LOAD_TEARDOWN_KEY = "load_teardown"

_context: Optional[Any] = None
_service: Optional[Any] = None
_status_widget: Optional[Any] = None
_beacon: Optional[Any] = None
_api_server: Optional[Any] = None
_api_external = 0
#: Polls the instance this one deferred the API to; see `_watch_external_api`.
_api_watch: Optional[Any] = None
#: How often a deferring instance checks that the serving one is still there.
API_WATCH_INTERVAL_MS = 5000
_runtime_modules: dict[str, Any] = {}


def _runtime_module(name: str) -> Any:
    # The host purges sys.modules on reload. Keep the modules that own this
    # load's resources so its teardown cannot resolve to the new load instead.
    if name not in _runtime_modules:
        _runtime_modules[name] = importlib.import_module(f".{name}", __name__)
    return _runtime_modules[name]


def get_context() -> Optional[Any]:
    """The PluginContext captured in :func:`initialize`."""
    return _context


def get_service(create: bool = True, store: Optional[Any] = None) -> Optional[Any]:
    """The session-scoped :class:`~job_manager.service.JobService`.

    Created lazily on first use so merely loading the plugin costs nothing and
    no network activity starts until there is a reason for it. ``store`` adopts
    an already-loaded :class:`~job_manager.store.JobStore` rather than reading
    the same files a second time.
    """
    global _service
    if _service is None and create:
        from .service import JobService

        for name in ("presence", "notify", "web_service", "taskbar"):
            _runtime_module(name)
        _service = JobService(store=store)
        # Before the status widget: a host with no status bar still gets told
        # when its jobs end.
        _service.job_finished.connect(_notify_finished)
        _install_status_widget(_service)
        _install_presence(_service)
        _install_beacon()
    return _service


def get_api_server(create: bool = True) -> Optional[Any]:
    """The local API server object, whether or not it is listening.

    Building one starts nothing: it owns a socket only after :func:`start_api`.
    """
    global _api_server
    if _api_server is None and create:
        from .api_server import JobApiServer

        _api_server = JobApiServer(get_service())
    return _api_server


def start_api(port: int = 0) -> int:
    """Start listening on 127.0.0.1. Returns the port, or 0 if it failed.

    Never called on its own initiative -- only from the preference being on at
    load, or the user switching it on. See :func:`_resume_api`.
    """
    global _api_external
    server = get_api_server()
    if server is None:
        return 0
    if server.running:
        return server.port
    # Another MoleditPy already serves this state directory: a second listener
    # would overwrite its endpoint file and leave clients following whichever
    # instance started last.
    from .api_core import live_endpoint

    other = live_endpoint(_service.store.directory)
    if other is not None:
        _api_external = int(other["port"])
        logging.info(
            "Job Manager: the local API is already served by another instance on port %s",
            _api_external,
        )
        _watch_external_api()
        return _api_external
    _api_external = 0
    try:
        return server.start(port or int(_service.store.get_pref("api_port", 0) or 0))
    except Exception as exc:
        logging.exception("Job Manager: the local API could not start")
        if _context is not None:
            _context.show_status_message(f"Job Manager API: {exc}", 5000)
        return 0


def stop_api() -> None:
    """Stop listening, and take the endpoint file with it."""
    global _api_external
    _api_external = 0
    _stop_api_watch()
    if _api_server is not None:
        try:
            _api_server.stop()
        except Exception:
            logging.debug("Job Manager: the local API did not stop cleanly", exc_info=True)


def _watch_external_api() -> None:
    """Take the API over if the instance this one deferred to stops serving it.

    Without this, closing the MoleditPy that serves the API (its `stop` removes
    the endpoint file) leaves a second, still-running MoleditPy with the API
    switched on in its preferences but nothing listening.
    """
    global _api_watch
    if _api_watch is None:
        from PySide6.QtCore import QTimer

        _api_watch = QTimer()
        _api_watch.setInterval(API_WATCH_INTERVAL_MS)
        _api_watch.timeout.connect(_check_external_api)
    _api_watch.start()


def _stop_api_watch() -> None:
    if _api_watch is not None:
        _api_watch.stop()


def _check_external_api() -> None:
    """One poll of `_watch_external_api`: start our own server once the other has gone."""
    try:
        if (
            _service is None
            or api_is_running()
            or not _service.store.get_pref("api_enabled", False)
        ):
            _stop_api_watch()
            return
        from .api_core import live_endpoint

        if live_endpoint(_service.store.directory) is not None:
            return
        _stop_api_watch()
        logging.info("Job Manager: the instance serving the local API has gone; taking over")
        # Defers, and watches again, if yet another instance got there first.
        start_api()
    except Exception:
        logging.exception("Job Manager: taking over the local API failed")
        if _context is not None:
            _context.show_status_message("Job Manager API: could not take over the local API", 5000)


def api_external_port() -> int:
    """Port of the API another instance serves and this one deferred to, else 0."""
    return _api_external


def api_is_running() -> bool:
    return bool(_api_server is not None and _api_server.running)


def _resume_api(store: Optional[Any] = None) -> None:
    """Start the API at load when the user has switched it on before.

    Takes the store the startup peek already read rather than reading it
    again: two JobStores at launch parse both files twice and leave two views
    of the same jobs. A session with the API off still builds no service.
    """
    store = store if store is not None else (_service.store if _service is not None else None)
    if store is None or not store.get_pref("api_enabled", False):
        return
    get_service(store=store)
    start_api()


def _finished_words() -> dict:
    """What each terminal state is called in a notification.

    Read at a glance with no monitor open to give it context, so "failed"
    rather than "FAILED". Keyed by the canonical constants, not by literals: a
    state that was renamed would otherwise silently fall back to its own name.
    """
    from .models import STATE_CANCELLED, STATE_DONE, STATE_FAILED, STATE_LOST

    return {
        STATE_DONE: "finished",
        STATE_FAILED: "failed",
        STATE_CANCELLED: "was cancelled",
        STATE_LOST: "disappeared from the queue",
    }


def _notify_finished(job_id: str, state: str) -> None:
    """Say that a job ended: on this desktop, and in a chat room if asked."""
    if _service is None or not _service.store.get_pref("notify_on_finish", True):
        return
    job = _service.store.jobs.get(job_id)
    if job is None:
        return
    wording = _finished_words().get(state, state.lower())
    message = f"{job.name} {wording} on {job.host_name}."
    try:
        from . import notify

        notify.notify("MoleditPy job manager", message)
    except Exception:
        logging.debug("Job Manager: could not raise a notification", exc_info=True)
    # Separately, and after: a chat room is the notification for the case where
    # nobody is at this desktop to see the other one, so a tray that refuses the
    # message must not take this with it.
    try:
        from . import webhook

        url = str(_service.store.get_pref("notify_webhook", "") or "")
        if _service.store.get_pref("notify_chat", False):
            webhook.post_async(url, "MoleditPy job manager", message)
    except Exception:
        logging.debug("Job Manager: could not post to the chat webhook", exc_info=True)


def _install_status_widget(service) -> None:
    """Put the job counter in the host's status bar, once."""
    global _status_widget
    if _status_widget is not None or _context is None:
        return
    try:
        from .status_widget import install

        _status_widget = install(
            _context.get_main_window(), service, on_click=lambda: show_monitor(_context)
        )
    except Exception:
        # A missing status bar, or a host that lays its own out differently, is
        # not a reason to leave the user without a working plugin.
        logging.debug("Job Manager: no status bar indicator", exc_info=True)


def _install_presence(service) -> None:
    """The tray menu, task bar progress and title counts. See :mod:`.presence`.

    Only inside MoleditPy: every action below asks the plugin context. The
    standalone monitor and the tray process install their own, wired to their
    own windows, and one built here first would only be torn down again.
    """
    if _context is None:
        return
    try:
        from . import presence

        main_window = _context.get_main_window()
        presence.install(
            service,
            main_window,
            {
                "monitor": lambda: show_monitor(_context),
                "submit": lambda: show_submit(_context),
                "host_monitor": lambda: show_host_monitor_standalone(_context),
                "select_job": lambda job_id: show_job(job_id, _context),
                "settings": lambda: show_settings(_context),
            },
        )
    except Exception:
        logging.debug("Job Manager: no tray or task bar presence", exc_info=True)


def _mark_opened() -> None:
    """A Job Manager window was opened here: see TrayController.keep_running."""
    try:
        from . import presence

        current = presence.current()
        if current is not None and current.tray is not None:
            current.tray.mark_opened()
    except Exception:
        logging.debug("Job Manager: opening not recorded", exc_info=True)


def _acknowledge_failures() -> None:
    """The monitor is in front of the user: stop flagging failures as unseen."""
    try:
        from . import presence

        current = presence.current()
        if current is not None:
            current.acknowledge()
    except Exception:
        logging.debug("Job Manager: failures not acknowledged", exc_info=True)


def _install_beacon() -> None:
    """Say a Job Manager runs in this MoleditPy, and answer a standalone launch.

    Only once the plugin has a service: a MoleditPy where the Job Manager was
    never opened tracks nothing, and a standalone monitor started beside it
    has nothing to defer to. See :mod:`.instances`.
    """
    global _beacon
    if _beacon is not None or _context is None:
        return
    try:
        from . import instances
        from .beacon import InstanceBeacon
        from .store import default_data_dir

        _beacon = InstanceBeacon(
            default_data_dir(),
            instances.ROLE_MOLEDITPY,
            {
                instances.ACTION_SHOW_MONITOR: lambda: show_monitor(_context),
                instances.ACTION_SHOW_HOST_MONITOR: lambda: show_host_monitor_standalone(_context),
            },
            state_provider=lambda: getattr(_service, "monitor_view_state", None) or {},
        )
        _beacon.start()
    except Exception:
        logging.debug("Job Manager: not registered as a running instance", exc_info=True)
        _beacon = None


#: View state read over the loopback socket from the instance stopped in
#: :func:`_take_tracking_back`, consumed immediately by :func:`initialize`.
_taken_over_view_state: dict = {}


def _take_tracking_back() -> "tuple[bool, bool]":
    """Stop the standalone or tray Job Manager already tracking the jobs.

    Before the job list is read: that process may be part way through saving
    it, and two trackers would query every host twice and announce every job
    ending twice -- a standalone monitor opened before MoleditPy did exactly
    that, down to fighting this plugin for the API and web monitor ports.
    See :mod:`.handoff` and :mod:`.instances`.

    ``(took_over, reopen_monitor)``: took_over when there was one to take
    over from, so this session counts as having opened the Job Manager;
    reopen_monitor when a standalone window was closed doing it, so the
    monitor comes back inside MoleditPy instead of vanishing.
    """
    global _taken_over_view_state
    _taken_over_view_state = {}
    took_over = False
    reopen_monitor = False
    try:
        from . import instances
        from .store import default_data_dir

        directory = default_data_dir()
        # A tray process the last MoleditPy started may not have registered yet.
        instances.wait_while_starting(directory)
        for data in instances.live_instances(directory):
            if data.get("role") in (instances.ROLE_TRAY, instances.ROLE_STANDALONE):
                took_over = True
                state = instances.read_view_state(data)
                monitor_was_open = bool(state.pop("monitor_open", False))
                if not _taken_over_view_state and state:
                    _taken_over_view_state = state
                pid = int(data["pid"])
                instances.send_request(directory, pid, instances.ACTION_STOP)
                if instances.wait_until_gone(directory, pid):
                    reopen_monitor = (
                        reopen_monitor
                        or data.get("role") == instances.ROLE_STANDALONE
                        or monitor_was_open
                    )
                else:
                    # Withdrawn, not left pending: a hung process that
                    # recovers later must not quit out of nowhere.
                    instances.withdraw_request(directory, pid)
                    logging.warning("Job Manager: the other Job Manager did not stop")
    except Exception:
        logging.debug("Job Manager: the other Job Manager was not stopped", exc_info=True)
    return took_over, reopen_monitor


def _keep_what_was_taken_over(store: Optional[Any] = None) -> None:
    """A Job Manager that was running before this MoleditPy keeps running after it.

    Taking it over must not turn "Keep tracking jobs after MoleditPy closes"
    off for this session: the user had it running, so it is as good as opened
    here -- and handed back to a tray process on the way out, jobs or not.
    """
    get_service(store=store)
    _mark_opened()


def _adopt_view_state(
    took_over: bool, previous_view: Optional[dict] = None
) -> None:
    """Carry the Job Monitor's filter and sort across a handoff or reload."""
    global _taken_over_view_state
    taken = _taken_over_view_state if took_over else {}
    _taken_over_view_state = {}
    view_state = taken or (dict(previous_view) if previous_view else {})
    if view_state and _service is not None and hasattr(_service, "monitor_view_state"):
        _service.monitor_view_state = {**_service.monitor_view_state, **view_state}


def _startup_store() -> Optional[Any]:
    """The job list, read once at load for everything that has to peek at it.

    Reading it costs nothing that would not be paid anyway, and an empty list
    still means not a single byte of network traffic.
    """
    try:
        from .store import JobStore

        return JobStore()
    except Exception:
        logging.debug("Job Manager: could not read the job list at startup", exc_info=True)
        return None


def _resume_tracking(store: Optional[Any] = None) -> None:
    """Start polling at launch when jobs from a previous session are running.

    The service used to be built only by opening the monitor, so a restart with
    three jobs on a cluster silently stopped tracking every one of them: no
    polling, no auto-download, until the user happened to open the window. The
    store is read either way, so peeking at it first costs nothing -- and an
    empty job list still means not a single byte of network traffic.
    """
    if _service is not None or store is None or not store.active_jobs():
        return
    # The store just read is the one the service adopts, rather than parsing
    # both files again a line later.
    get_service(store=store)


def forget_window() -> None:
    """Drop the registered window so the next open builds a live one.

    A dialog that stays registered after being closed comes back as a stale
    widget whose signals are already torn down.
    """
    if _context is not None:
        try:
            _context.register_window(WINDOW_KEY, None)
        except Exception:
            logging.debug("Job Manager: could not deregister the window", exc_info=True)


def open_job_file(path: str) -> None:
    """Open a saved job list in the monitor. Registered with the host.

    Makes ``.pmejdb`` and ``.pmejbs`` file types the application knows: File > Import, the
    command line and a drop onto the main window all land here.
    """
    show_monitor(_context)
    window = _context.get_window(WINDOW_KEY) if _context is not None else None
    if window is not None:
        from PySide6.QtCore import QTimer

        def open_list() -> None:
            try:
                window.open_job_list(path)
            except Exception:
                logging.exception("Job Manager: could not open the job list %s", path)

        # open_job_list can ask a question, and a drop on the main window lands
        # here: a modal dialog inside the drop keeps the drag source frozen.
        QTimer.singleShot(0, open_list)


def handle_dropped_file(path: str) -> bool:
    """Open a job list dropped onto the main window. True when it was ours.

    Only ``.pmejdb`` and ``.pmejbs``. Input extensions are deliberately *not* claimed
    application-wide: taking ``.inp`` and ``.xyz`` would stop a drop on the
    main window doing the obvious thing, which is opening the molecule. The
    monitor and the wizard accept those themselves, where the meaning of a drop
    is unambiguous.
    """
    from .store import JOB_EXTENSIONS

    if not path or not path.lower().endswith(JOB_EXTENSIONS):
        return False
    try:
        open_job_file(path)
    except Exception:
        logging.exception("Job Manager: could not open the dropped job list %s", path)
        return False
    return True


def _retire_previous_load(context) -> "tuple[bool, dict]":
    """Shut down everything a previous load of this plugin left running.

    The host reloads a plugin by re-executing the package as new module objects
    and calls no teardown hook. The old load's API server kept its port, and
    its service kept polling: two pollers queried every host, the status bar
    showed two counters, and every finished job was announced twice. Each load
    therefore keeps its ``shutdown`` in the host's per-plugin registry, which
    outlives the re-execution, and the next load calls it before doing anything
    -- the old module's own globals being the only place its service is still
    reachable.

    A load from before 2.0 registered only its ``stop_api``; that function's
    globals are its module's, so its ``shutdown`` is found through them.

    True when the previous load had the Job Manager opened, or had taken it
    over from a tray process: see :func:`_previous_load_opened`.
    """
    opened = False
    previous_view: dict = {}
    previous = context.get_window(LOAD_TEARDOWN_KEY)
    if not callable(previous):
        stop_previous_api = context.get_window(API_TEARDOWN_KEY)
        if callable(stop_previous_api):
            module_globals = getattr(stop_previous_api, "__globals__", None) or {}
            previous = module_globals.get("shutdown") or stop_previous_api
    # Calling initialize twice on the same module is not a reload, and must not
    # take down what this very load is tracking.
    if callable(previous) and previous is not shutdown:
        # Its windows first: they hold the old service, and once it is shut
        # down a monitor left open would show a list that never updates. Each
        # deregisters itself on close, so the next open builds a live one.
        for key in (WINDOW_KEY, HOST_MONITOR_WINDOW_KEY):
            try:
                window = context.get_window(key)
                if window is not None:
                    window.close()
                    context.register_window(key, None)
            except Exception:
                logging.debug("Job Manager: the previous load's %s stayed", key, exc_info=True)
        opened = _previous_load_opened(previous)
        previous_view = _previous_load_view_state(previous)
        try:
            previous()
        except Exception:
            logging.debug("Job Manager: the previous load did not shut down", exc_info=True)
    # Both: a downgrade to a load that only knows the API key still finds it.
    context.register_window(API_TEARDOWN_KEY, stop_api)
    context.register_window(LOAD_TEARDOWN_KEY, shutdown)
    return opened, previous_view


def _previous_load_view_state(previous: Any) -> dict:
    """View choices (state filter, sort) from the load ``previous`` shuts down."""
    try:
        module_globals = getattr(previous, "__globals__", None) or {}
        old_service = module_globals.get("_service")
        state = getattr(old_service, "monitor_view_state", None)
        return dict(state) if isinstance(state, dict) else {}
    except Exception:
        logging.debug("Job Manager: the previous load's view state was not read", exc_info=True)
        return {}


def _previous_load_opened(previous: Any) -> bool:
    """Whether the load ``previous`` shuts down counted as opened.

    A reload -- updating the plugin from the Plugin Installer, say -- builds a
    new tray controller that starts out unopened. A session that took the Job
    Manager over from a tray process then found nothing left to take over, and
    closing MoleditPy ended the Job Manager instead of handing it back.
    """
    try:
        module_globals = getattr(previous, "__globals__", None) or {}
        old_presence = (module_globals.get("_runtime_modules") or {}).get("presence")
        current = old_presence.current() if old_presence is not None else None
        tray = getattr(current, "tray", None)
        return bool(getattr(tray, "opened", False))
    except Exception:
        logging.debug("Job Manager: the previous load's state was not read", exc_info=True)
        return False


def initialize(context) -> None:
    """Entry point called by the host at plugin load."""
    global _context
    opened_before, previous_view = _retire_previous_load(context)
    _context = context
    # Extensions rather than the Plugin menu. The host has no Extensions menu
    # of its own and creates it on demand, so this is a top-level entry.
    # add_menu_action, not add_plugin_menu: the latter is hard-wired to
    # "Plugin/<path>". Both have existed since v3, so no fallback is needed.
    context.add_menu_action("Extensions/Job Manager/Job Monitor", lambda: show_monitor(context))
    # Standalone: opens only the host panel, not the job monitor behind it --
    # for the case this window is built for, watching machines with nothing
    # queued yet, where building the job monitor first was wasted work (and a
    # second window to close).
    context.add_menu_action(
        "Extensions/Job Manager/Host Monitor", lambda: show_host_monitor_standalone(context)
    )
    context.add_menu_action("Extensions/Job Manager/Submit Job...", lambda: show_submit(context))
    context.add_menu_action("Extensions/Job Manager/Settings...", lambda: show_settings(context))
    # Its own entry rather than a tick in the monitor's preferences row: this
    # is where the token is read from, and a user following the API
    # documentation should not have to open a job window to find it.
    context.add_menu_action("Extensions/Job Manager/Local API...", lambda: show_api_dialog(context))
    # Last, and the only entry that reaches nothing on a host: which version is
    # running is what a bug report needs, and once the plugin is installed the
    # Installer's listing is no longer in front of anyone.
    context.add_menu_action("Extensions/Job Manager/About...", lambda: show_about(context))

    from .store import JOB_EXTENSIONS

    try:
        for extension in JOB_EXTENSIONS:
            context.register_file_opener(extension, open_job_file)
    except AttributeError:
        # Host older than the file-opener API; the menu entries still work.
        logging.debug("Job Manager: this host has no register_file_opener")

    try:
        # Priority 0: this handler answers for the two job-list extensions and declines
        # everything else, so it has no reason to get in front of a plugin
        # that wants a say in the file types it does claim.
        context.register_drop_handler(handle_dropped_file, 0)
    except AttributeError:
        logging.debug("Job Manager: this host has no register_drop_handler")

    # One store for both peeks: each used to build its own, which parses both
    # files twice at every launch.
    took_over, reopen_monitor = _take_tracking_back()
    store = _startup_store()
    _resume_tracking(store)
    if took_over or opened_before:
        _keep_what_was_taken_over(store)
        _adopt_view_state(took_over, previous_view)
    # After tracking, so an API that is on adopts the service that resume
    # already built rather than making a second one.
    _resume_api(store)
    _resume_web(store)
    if reopen_monitor:
        # The standalone window the user had open was closed to take over;
        # bring the monitor back here rather than making it vanish.
        show_monitor(context)


def _resume_web(store: Optional[Any] = None) -> None:
    """Serve the web view at load when the user left it on.

    It used to start only with the Host Monitor window, so a saved link on a
    phone loaded a blank page until someone opened that window at the desk.
    A session with it off still builds no service.
    """
    store = store if store is not None else (_service.store if _service is not None else None)
    if store is None or not store.get_pref("host_monitor_web", False):
        return
    try:
        from . import web_service

        web_service.resume(get_service(store=store))
    except Exception:
        logging.warning("Job Manager: the web monitor did not start", exc_info=True)


def run(mw) -> None:
    """Legacy Plugins-menu entry."""
    show_monitor(_context)


def show_monitor(context=None) -> None:
    """Open (or raise) the singleton job monitor."""
    context = context or _context
    if context is None:
        return
    window = context.get_window(WINDOW_KEY)
    if window is not None:
        from .window_utils import bring_to_front

        bring_to_front(window)
        _mark_opened()
        _acknowledge_failures()
        return
    try:
        from .jobs_dialog import JobsDialog

        service = get_service()
        window = JobsDialog(service, parent=None)
        context.register_window(WINDOW_KEY, window)
        window.show()
        _mark_opened()
        _acknowledge_failures()
    except Exception as exc:
        logging.exception("Job Manager: could not open the job monitor")
        context.show_status_message(f"Job Manager: {exc}", 5000)


def show_job(job_id: str, context=None) -> None:
    """Open the monitor with one job selected -- the tray's job list lands here."""
    context = context or _context
    if context is None:
        return
    show_monitor(context)
    window = context.get_window(WINDOW_KEY)
    if window is not None and hasattr(window, "select_job"):
        window.select_job(job_id)


def show_settings(context=None) -> None:
    """Every standing preference, in one window, from the menu or the tray."""
    context = context or _context
    try:
        from .settings_dialog import SettingsDialog
        from .window_utils import exec_once

        exec_once("settings", lambda: SettingsDialog(get_service(), None))
    except Exception as exc:
        logging.exception("Job Manager: could not open the settings")
        if context is not None:
            context.show_status_message(f"Job Manager: {exc}", 5000)


def show_submit(context=None) -> None:
    """Open the submit wizard, creating the monitor behind it."""
    context = context or _context
    if context is None:
        return
    show_monitor(context)
    window = context.get_window(WINDOW_KEY)
    if window is not None:
        window.open_submit_dialog()


def show_host_monitor_standalone(context=None) -> None:
    """Open (or raise) the host monitor on its own -- no job monitor window.

    The job monitor is a QDialog that stays fully independent (see
    window_utils.make_independent); the host monitor already was one too, but
    every route to it went through show_monitor() first, so the Extensions
    menu could not open one without also raising the other. This registers
    the host monitor under its own window key so it is a standalone window
    like the job monitor is, not a side effect of opening it.
    """
    context = context or _context
    if context is None:
        return
    window = context.get_window(HOST_MONITOR_WINDOW_KEY)
    if window is not None:
        from .window_utils import bring_to_front

        # Minimised, it used to stay minimised: show() and raise_() leave it so.
        bring_to_front(window)
        _mark_opened()
        return
    try:
        from .host_monitor import HostMonitorDialog

        service = get_service()
        window = HostMonitorDialog(service, parent=None)
        context.register_window(HOST_MONITOR_WINDOW_KEY, window)
        window.finished.connect(lambda *_: context.register_window(HOST_MONITOR_WINDOW_KEY, None))
        window.show()
        _mark_opened()
    except Exception as exc:
        logging.exception("Job Manager: could not open the host monitor")
        context.show_status_message(f"Job Manager: {exc}", 5000)


def submit_file(paths, name: str = "") -> bool:
    """Open the submit wizard prefilled with an input file. **Public API.**

    This is the handoff other plugins use: an input generator that has just
    written a file calls it to offer "run this on the cluster" without knowing
    anything about hosts, schedulers or transports. Callers find this plugin
    through the host's plugin list and check for this attribute, so the name
    and signature are a contract -- do not rename either.

    ``paths`` is one path or a list of them; the first is the file passed to
    the command. Returns True if the wizard was opened.

    The wizard opens on a host with an equal path (local mirror) configured
    where there is one, rather than on whichever host was used last: work
    arriving this way has no host in mind, and a mirrored host is the one
    whose results need no downloading.
    """
    if isinstance(paths, str):
        paths = [paths]
    files = [p for p in (paths or []) if p]
    if not files or _context is None:
        return False
    show_monitor(_context)
    window = _context.get_window(WINDOW_KEY)
    if window is None:
        return False
    try:
        window.open_submit_dialog(files=files, name=name, handoff=True)
    except Exception:
        logging.exception("Job Manager: could not open the submit wizard")
        return False
    return True


def show_api_dialog(context=None) -> None:
    """Open the Local API window: the switch, the port, and the token."""
    context = context or _context
    if context is None:
        return
    try:
        from .api_dialog import ApiDialog
        from .window_utils import exec_once

        exec_once("api", lambda: ApiDialog(get_service(), parent=None))
    except Exception as exc:
        logging.exception("Job Manager: could not open the API window")
        context.show_status_message(f"Job Manager: {exc}", 5000)


def show_about(context=None) -> None:
    """Open the About window: name, version, and where to report a problem."""
    context = context or _context
    try:
        from .about_dialog import AboutDialog
        from .window_utils import exec_once

        exec_once("about", lambda: AboutDialog(parent=None))
    except Exception as exc:
        logging.exception("Job Manager: could not open the About window")
        if context is not None:
            context.show_status_message(f"Job Manager: {exc}", 5000)


def submit_job(request: dict) -> dict:
    """Submit a job from a dict, with no wizard and no user interaction.

    **Public API**, and the same one the HTTP route serves -- a plugin running
    inside MoleditPy calls this instead of going out over a socket to reach the
    process it is already in. ``request`` takes the fields documented in
    docs/API.md (``host`` plus ``command`` or ``preset``, ``files``, ...);
    the job record comes back as a dict.

    Raises :class:`~job_manager.api_core.ApiError` for a request that cannot be
    served, whose ``message`` is written to be shown to a user as it is.

    Must be called on the GUI thread, like every other writer of the job store.
    """
    from .api_core import JobApi

    return JobApi(get_service()).submit(request)["job"]


def shutdown() -> None:
    """Stop polling and release worker threads (called on plugin reload)."""
    global _service, _status_widget, _api_server, _beacon
    # First: the socket is the one thing that can still bring in work, and a
    # request arriving while the service is being torn down would find half a
    # plugin. Unconditional, since a listening server outlives a reload.
    stop_api()
    if _api_server is not None:
        retire = getattr(_api_server, "deleteLater", None)
        if callable(retire):
            retire()
    _api_server = None
    if _beacon is not None:
        try:
            _beacon.stop()
        except Exception:
            logging.debug("Job Manager: the instance beacon did not stop", exc_info=True)
        _beacon = None
    # Before the service goes: the tray menu and the task bar progress read it,
    # and keep-running must be undone while a main window can still be shown.
    try:
        _runtime_module("presence").uninstall()
    except Exception:
        logging.debug("Job Manager: presence teardown failed", exc_info=True)
    if _status_widget is not None:
        try:
            _status_widget.detach()
        except Exception:
            logging.debug("Job Manager: status widget teardown failed", exc_info=True)
        _status_widget = None
    if _service is not None:
        try:
            # The socket and the sampler, before the service they read.
            _runtime_module("web_service").shutdown_for(_service)
        except Exception:
            logging.debug("Job Manager: web monitor teardown failed", exc_info=True)
        try:
            _service.shutdown()
        except Exception:
            logging.debug("Job Manager: shutdown failed", exc_info=True)
        _service = None
        # Unconditionally, not only via the widget: a host with no status bar
        # never gets one, and a badge that outlives the plugin would leave
        # MoleditPy's icon claiming jobs are running for the rest of the run.
        try:
            _runtime_module("taskbar").clear_badge()
        except Exception:
            logging.debug("Job Manager: the badge was not cleared", exc_info=True)
        # Same reasoning for the tray icon: one left behind outlives the plugin
        # that put it there, and clicking it would reach nothing.
        try:
            _runtime_module("notify").shutdown()
        except Exception:
            logging.debug("Job Manager: the tray icon was not removed", exc_info=True)
