"""Job monitor: the live table of tracked jobs.

A model/view table rather than a QTableWidget, so a poll result repaints the
affected rows instead of rebuilding every cell on a timer.
"""

from __future__ import annotations

import json
import logging
import os
import time
from html import escape
from typing import Any, List, Optional

from PySide6.QtCore import (
    QEvent,
    Qt,
    QPoint,
    QTimer,
    Slot,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QMenuBar,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QTableView,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from . import PLUGIN_VERSION
from .credentials import ensure_password
from .job_actions import (
    FORCE_ACTION_TEXT as FORCE_ACTION_TEXT,
)
from .job_actions import (
    RECHECK_ACTION_TEXT as RECHECK_ACTION_TEXT,
)
from .job_actions import create_job_actions
from .job_table import (
    _STATE_COLORS as _STATE_COLORS,
)
from .job_table import (
    COLUMNS as COLUMNS,
)
from .job_table import (
    JOB_STATE_FILTERS as JOB_STATE_FILTERS,
)
from .job_table import (
    JobFilterProxyModel as JobFilterProxyModel,
)
from .job_table import (
    JobTableModel as JobTableModel,
)
from .job_table import (
    _DescendingFirstHeaderView as _DescendingFirstHeaderView,
)
from .job_table import (
    _StateColorDelegate as _StateColorDelegate,
)
from .job_table import (
    format_duration as format_duration,
)
from .job_table import (
    format_stamp as format_stamp,
)
from .models import (
    STATE_BLOCKED,
    STATE_DONE,
    STATE_FAILED,
    STATE_LOST,
    STATE_NEW,
    STATE_PENDING,
    STATE_HELD,
    STATE_QUEUED,
    hold_reasons,
    STATE_SUBMITTED,
    STATE_UPLOADING,
    Job,
    queue_position,
)
from .result_view import (
    TEXT_EXTENSIONS as TEXT_EXTENSIONS,
)
from .result_view import (
    TEXT_VIEW_LIMIT as TEXT_VIEW_LIMIT,
)
from .result_view import (
    clear_document as clear_document,
)
from .result_view import (
    is_text_file as is_text_file,
)
from .result_view import (
    open_in_host as open_in_host,
)
from .result_view import (
    pick_primary_result as pick_primary_result,
)
from .result_view import (
    read_text_for_view as read_text_for_view,
)
from .result_view import (
    show_text_window as show_text_window,
)
from .service import JobService
from .store import (
    JOB_EXTENSION,
    JOB_EXTENSIONS,
    LEGACY_JOB_EXTENSION,
)
from . import job_database
from .tasks import gone, run_async
from .theme import (
    apply_theme,
)
from .ui_actions import action_button, action_toolbar, populate_menu
from .window_utils import accept_drop_as_copy, make_independent

#: Job lists this window opens -- archived or not. .json covers files written
#: before the extension existed.
JOB_LIST_EXTENSIONS = (*JOB_EXTENSIONS, ".json")
DATABASE_FILTER = f"Job database (*{JOB_EXTENSION})"
LEGACY_LIST_FILTER = f"Legacy job list (*{LEGACY_JOB_EXTENSION})"
JOB_LIST_FILTER = f"Job lists (*{JOB_EXTENSION} *{LEGACY_JOB_EXTENSION} *.json);;All files (*)"

#: Used for the two banners above the table. Palette roles, not fixed pastels:
#: the old pair read as navy on near-white in a dark theme.
from .theme import CY_ACCENT2 as _ACCENT2  # noqa: E402 – after other imports


def _record_name(job) -> str:
    from .job_metadata import metadata_name_for

    return metadata_name_for(job) if job.remote_dir else ""


def _note_history_lines(job) -> List[str]:
    """Each note the job has had, newest last: when, who, what."""
    lines = []
    for entry in job.note_history or []:
        if not isinstance(entry, dict):
            continue
        by = entry.get("by") or {}
        if isinstance(by, dict):
            who = "@".join(str(part) for part in (by.get("user"), by.get("machine")) if part)
        else:
            # The Job Server records who changed a note as a bare user name.
            who = str(by)
        try:
            stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(float(entry.get("at") or 0)))
        except (TypeError, ValueError, OverflowError, OSError):
            stamp = "-"
        text = str(entry.get("note") or "(cleared)").replace("\n", " ")
        lines.append(f"{stamp} {who}: {text}".strip())
    return lines


BANNER_STYLE = (
    f"background: palette(alternate-base); color: palette(text); "
    f"border: 1px solid palette(mid); border-left: 3px solid {_ACCENT2}; "
    "padding: 6px 10px; border-radius: 4px;"
)


#: Past this many, a drop asks before opening a submit window per file.
MANY_SUBMIT_WINDOWS = 10


class JobsDialog(QDialog):
    """The main Job Manager window."""

    def __init__(self, service: JobService, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.service = service
        # The version is in the title of every window: a bug report that names
        # it is worth several rounds of asking.
        #: Without the job counts, which :meth:`_show_counts` puts in front.
        self._base_title = f"Job Manager {PLUGIN_VERSION} - Job Monitor"
        self._title_counts = ""
        self.setWindowTitle(self._base_title)
        make_independent(self)
        self._submit_windows: List[QDialog] = []
        apply_theme(self)
        self.resize(940, 560)
        #: Non-empty while a cleared list is being viewed read-only.
        self._archive_path = ""
        #: The open log window, if any; the tail goes there instead of the
        #: four-line strip at the bottom.
        self._tail_dialog: Optional[QDialog] = None
        self._host_monitor: Optional[QDialog] = None
        self._detail_dialogs: List[QDialog] = []
        self.setAcceptDrops(True)
        self._busy_actions: set[str] = set()
        self.model = JobTableModel(service, self)
        self._build_ui()
        self._restore_view_state()
        self._connect_service()
        self._update_actions()
        # Elapsed is only redrawn when the model changes, which is on a poll
        # result -- without a separate repaint it advanced in jumps.
        self._ticker = QTimer(self)
        self._ticker.setInterval(1000)
        self._ticker.timeout.connect(self._tick_elapsed)
        self._ticker.start()
        self._attach_presence()
        if hasattr(self.service, "monitor_open"):
            self.service.monitor_open = True

    # --- construction -------------------------------------------------------

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)
        self._create_actions()
        self._build_menus(layout)
        self._build_toolbar(layout)
        self._build_banners(layout)
        self._build_filter(layout)
        self._build_table(layout)
        self._build_job_toolbar(layout)
        self.lbl_status = QLabel("")
        layout.addWidget(self.lbl_status)

    def _create_actions(self) -> None:
        callbacks = {
            "_cancel_selected": self._cancel_selected,
            "_clear_jobs": self._clear_jobs,
            "_download_selected": self._download_selected,
            "_export": self._export,
            "_convert_job_list": self._convert_job_list,
            "_force_selected": self._force_selected,
            "_priority_selected": self._priority_selected,
            "_dependency_selected": self._dependency_selected,
            "_note_selected": self._note_selected,
            "_hold_selected": self._hold_selected,
            "_release_selected": self._release_selected,
            "_load_archive": self._load_archive,
            "_open_job_list_file": self._open_job_list_file,
            "_open_selected_result": self._open_selected_result,
            "_open_ssh_terminal": self._open_ssh_terminal,
            "_open_job_ssh_terminal": self._open_job_ssh_terminal,
            "_rebuild_from_folder": self._rebuild_from_folder,
            "_restore_from_host": self._restore_from_host,
            "_write_job_records": self._write_job_records,
            "_recheck_selected": self._recheck_selected,
            "_refresh_now": self._refresh_now,
            "_reload_jobs": self._reload_jobs,
            "_remove_selected": self._remove_selected,
            "_resubmit_selected": self._resubmit_selected,
            "_show_details": self._show_details,
            "_tail_selected": self._tail_selected,
            "_tail_specific_file": self._tail_specific_file,
            "_use_default_job_list": self._use_default_job_list,
            "open_file_browser": self.open_file_browser,
            "open_host_monitor": self.open_host_monitor,
            "open_hosts_dialog": self.open_hosts_dialog,
            "open_settings": self.open_settings,
            "open_submit_dialog": self.open_submit_dialog,
        }
        self.job_actions, self._job_menu_actions = create_job_actions(self, callbacks)

    def _build_menus(self, layout: QVBoxLayout) -> None:
        self.menu_bar = QMenuBar(self)
        self.menu_bar.setNativeMenuBar(False)
        layout.setMenuBar(self.menu_bar)
        for label, keys in (
            (
                "&File",
                (
                    "open_default",
                    "open_list",
                    "archive",
                    "rebuild",
                    "restore_host",
                    "write_records",
                    None,
                    "save_as",
                    "convert",
                    "export_csv",
                    None,
                    "clear",
                ),
            ),
            ("&View", ("refresh", "reload", "host_monitor")),
            ("&Tools", ("hosts", "ssh_terminal", "file_browser", "settings")),
        ):
            menu = self.menu_bar.addMenu(label)
            populate_menu(menu, (self.job_actions[key] if key else None for key in keys))
        self.menu_job = QMenu("&Job", self)
        populate_menu(self.menu_job, self._job_menu_actions)
        self.menu_bar.insertMenu(self.menu_bar.actions()[1], self.menu_job)

    def _build_toolbar(self, layout: QVBoxLayout) -> None:
        self.toolbar = action_toolbar(
            self,
            (
                self.job_actions[key]
                for key in ("new", "refresh", "ssh_terminal", "file_browser", "host_monitor")
            ),
        )
        self.btn_new = self.toolbar.widgetForAction(self.job_actions["new"])
        self.btn_refresh = self.toolbar.widgetForAction(self.job_actions["refresh"])
        self.btn_host_monitor = self.toolbar.widgetForAction(self.job_actions["host_monitor"])
        self.btn_ssh_terminal = self.toolbar.widgetForAction(self.job_actions["ssh_terminal"])
        self.btn_file_browser = self.toolbar.widgetForAction(self.job_actions["file_browser"])
        layout.addWidget(self.toolbar)

    def _build_banners(self, layout: QVBoxLayout) -> None:
        self.lbl_archive = QLabel("")
        self.lbl_archive.setWordWrap(True)
        self.lbl_archive.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        self.lbl_archive.setStyleSheet(BANNER_STYLE)
        self.lbl_archive.setVisible(False)
        self.lbl_active_file = QLabel("")
        self.lbl_active_file.setWordWrap(True)
        self.lbl_active_file.setStyleSheet(BANNER_STYLE)
        self.lbl_active_file.setVisible(False)
        active_row = QHBoxLayout()
        active_row.addWidget(self.lbl_active_file, 1)
        self.btn_default_file = action_button(self.job_actions["open_default"], self)
        self.btn_default_file.setVisible(False)
        active_row.addWidget(self.btn_default_file)
        layout.addLayout(active_row)

        archive_row = QHBoxLayout()
        archive_row.addWidget(self.lbl_archive, 1)
        self.btn_back = QPushButton("Back to current jobs")
        self.btn_back.clicked.connect(self._exit_archive)
        self.btn_back.setVisible(False)
        archive_row.addWidget(self.btn_back)
        layout.addLayout(archive_row)

    def _build_filter(self, layout: QVBoxLayout) -> None:
        filter_row = QHBoxLayout()
        filter_row.addWidget(QLabel("Filter"))
        self.txt_filter = QLineEdit()
        self.txt_filter.setPlaceholderText("Filter jobs by name, host, queue id or state...")
        self.txt_filter.setClearButtonEnabled(True)
        self.txt_filter.textChanged.connect(self._apply_job_filter)
        filter_row.addWidget(self.txt_filter, 1)
        self.cmb_state_filter = QComboBox()
        self.cmb_state_filter.addItems(list(JOB_STATE_FILTERS))
        self.cmb_state_filter.setToolTip("Show jobs by state")
        self.cmb_state_filter.currentTextChanged.connect(self._apply_state_filter)
        filter_row.addWidget(self.cmb_state_filter)
        layout.addLayout(filter_row)

    def _build_table(self, layout: QVBoxLayout) -> None:
        splitter = QSplitter(Qt.Orientation.Vertical)

        self.table = QTableView()
        self.table.setHorizontalHeader(
            _DescendingFirstHeaderView(Qt.Orientation.Horizontal, self.table)
        )
        # A proxy between the table and the model: JobTableModel stays the
        # plain, testable read-only view of the store, addressed by source
        # row everywhere else (job_at, row_of, the elapsed ticker).
        self.proxy = JobFilterProxyModel(self)
        self.proxy.setSourceModel(self.model)
        self.table.setModel(self.proxy)
        self.table.setSortingEnabled(True)
        self.table.horizontalHeader().setSortIndicator(
            COLUMNS.index("No."), Qt.SortOrder.DescendingOrder
        )
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.verticalHeader().setDefaultSectionSize(24)
        header = self.table.horizontalHeader()
        header.setHighlightSections(False)
        header.setStretchLastSection(True)
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        # Stretching Name consumed only the space left by the other columns,
        # so it collapsed to an ellipsis in a narrow monitor.
        for column, width in enumerate((50, 180, 100, 75, 90, 90, 85, 115, 115, 60, 200)):
            header.resizeSection(column, width)
        header.sortIndicatorChanged.connect(self._on_sort_changed)
        self.table.setItemDelegateForColumn(COLUMNS.index("State"), _StateColorDelegate(self.table))
        self.table.selectionModel().selectionChanged.connect(lambda *_: self._update_actions())
        self.table.doubleClicked.connect(lambda *_: self._open_double_clicked())
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_row_menu)
        splitter.addWidget(self.table)

        self.txt_log = QPlainTextEdit()
        self.txt_log.setReadOnly(True)
        self.txt_log.setPlaceholderText("Job output and messages appear here.")
        splitter.addWidget(self.txt_log)
        splitter.setSizes([380, 160])
        layout.addWidget(splitter, 1)

    def _build_job_toolbar(self, layout: QVBoxLayout) -> None:
        self.job_toolbar = action_toolbar(
            self,
            (self.job_actions[key] for key in ("tail", "open", "download", "tail_file", "details")),
        )
        # Log first, at the left end: it is checked most often while a job runs.
        self.btn_tail = self.job_toolbar.widgetForAction(self.job_actions["tail"])
        self.btn_open = self.job_toolbar.widgetForAction(self.job_actions["open"])
        self.btn_download = self.job_toolbar.widgetForAction(self.job_actions["download"])
        self.btn_tail_file = self.job_toolbar.widgetForAction(self.job_actions["tail_file"])
        self.btn_details = self.job_toolbar.widgetForAction(self.job_actions["details"])
        spacer = QWidget(self.job_toolbar)
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.job_toolbar.addWidget(spacer)
        self.btn_job_actions = QToolButton(self)
        self.btn_job_actions.setProperty("jobManagerAction", True)
        self.btn_job_actions.setText("Job Actions")
        self.btn_job_actions.setMenu(self.menu_job)
        self.btn_job_actions.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.job_toolbar.addWidget(self.btn_job_actions)
        layout.addWidget(self.job_toolbar)

    def _connect_service(self) -> None:
        self._log_delivery_closed = False
        # Kept as a list so closeEvent can undo every one: the service outlives
        # this window, and a leaked connection keeps reloading a dead dialog.
        self._connections = [
            (self.service.jobs_changed, self.model.reload),
            (self.service.jobs_changed, self._update_actions),
            (self.service.job_updated, self.model.refresh_job),
            (self.service.job_updated, self._on_job_updated),
            (self.service.message, self._append_message),
            (self.service.error, self._append_error),
            (self.service.log_ready, self._show_log),
            (self.service.auto_results_ready, self._on_results_ready),
        ]
        for signal, slot in self._connections:
            signal.connect(slot)

    def _disconnect_service(self) -> None:
        for signal, slot in getattr(self, "_connections", []):
            try:
                signal.disconnect(slot)
            except TypeError:
                logging.debug("Job Manager: signal already disconnected")
        self._connections = []

    def _on_job_updated(self, _job_id: str = "") -> None:
        self._update_actions()

    def open_settings(self) -> None:
        """Every standing preference, in one window. See settings_dialog.py."""
        from .settings_dialog import SettingsDialog

        SettingsDialog(self.service, self).exec()

    # --- helpers ------------------------------------------------------------

    def viewing_archive(self) -> bool:
        return bool(self._archive_path)

    def _apply_job_filter(self, text: str) -> None:
        self.proxy.set_search_text(text)

    def _apply_state_filter(self, name: str) -> None:
        self.proxy.set_state_filter(name)
        state = getattr(self.service, "monitor_view_state", None)
        if state is not None and name in JOB_STATE_FILTERS:
            self.service.monitor_view_state = {**state, "state_filter": name}

    def _on_sort_changed(self, section: int, order: Qt.SortOrder) -> None:
        state = getattr(self.service, "monitor_view_state", None)
        if state is None or not (0 <= section < len(COLUMNS)):
            return
        self.service.monitor_view_state = {
            **state,
            "sort_column": COLUMNS[section],
            "sort_order": (
                "ascending" if order == Qt.SortOrder.AscendingOrder else "descending"
            ),
        }

    def _restore_view_state(self) -> None:
        """Show what the last Job Monitor of this session did: closing the
        window is not quitting, so the state filter and sort survive it."""
        state = getattr(self.service, "monitor_view_state", None) or {}
        name = state.get("state_filter")
        if name in JOB_STATE_FILTERS:
            self.cmb_state_filter.setCurrentText(name)
        column = state.get("sort_column")
        if isinstance(column, str) and column in COLUMNS:
            section = COLUMNS.index(column)
        elif isinstance(column, int) and 0 <= column < len(COLUMNS):
            section = column
        else:
            section = -1
        if section >= 0:
            raw_order = state.get("sort_order", "descending")
            if raw_order == "ascending" or raw_order == Qt.SortOrder.AscendingOrder:
                order = Qt.SortOrder.AscendingOrder
            else:
                order = Qt.SortOrder.DescendingOrder
            self.table.horizontalHeader().setSortIndicator(section, order)

    def _remember_view_state(self) -> None:
        state = getattr(self.service, "monitor_view_state", None)
        if state is None:
            return
        header = self.table.horizontalHeader()
        section = header.sortIndicatorSection()
        updated = {**state, "state_filter": self.cmb_state_filter.currentText()}
        if 0 <= section < len(COLUMNS):
            updated["sort_column"] = COLUMNS[section]
            updated["sort_order"] = (
                "ascending"
                if header.sortIndicatorOrder() == Qt.SortOrder.AscendingOrder
                else "descending"
            )
        self.service.monitor_view_state = updated

    def selected_job(self) -> Optional[Job]:
        rows = self.table.selectionModel().selectedRows() if self.table.selectionModel() else []
        if not rows:
            return None
        # The view's model is the sort/filter proxy, so map back to the
        # source model that actually holds the job.
        source = self.proxy.mapToSource(rows[0])
        return self.model.job_at(source.row())

    def _append_message(self, text: str) -> None:
        self.txt_log.appendPlainText(f"[{time.strftime('%H:%M:%S')}] {text}")
        self.lbl_status.setText(text)

    def _append_error(self, text: str) -> None:
        self._append_message(text)

    @Slot(str)
    def _show_log(self, text: str) -> None:
        if gone(self) or self._log_delivery_closed:
            return
        if self._tail_dialog is not None and not gone(self._tail_dialog):
            self._tail_dialog.set_text(text)
            return
        from .text_dialog import TextDialog

        self._tail_dialog = TextDialog(
            f"Job Manager {PLUGIN_VERSION} - Job Log",
            text,
            self,
            auto_refresh=False,
        )
        self._tail_dialog.finished.connect(self._clear_tail_dialog)
        self._tail_dialog.present()

    @Slot()
    def _clear_tail_dialog(self) -> None:
        if self.sender() is self._tail_dialog:
            self._tail_dialog = None

    def _show_row_menu(self, position) -> None:
        index = self.table.indexAt(position)
        if index.isValid():
            self.table.selectRow(index.row())
        self._update_actions()
        if self.selected_job() is None:
            return
        self.menu_job.exec(self.table.viewport().mapToGlobal(position))

    def _tick_elapsed(self) -> None:
        """Repaint the Elapsed cell of every job that is still going."""
        if not self.isVisible():
            return
        column = COLUMNS.index("Elapsed")
        for row in range(self.model.rowCount()):
            job = self.model.job_at(row)
            if job is not None and job.is_active:
                index = self.model.index(row, column)
                self.model.dataChanged.emit(index, index)

    def viewing_reconstructed(self) -> bool:
        """True while the list in use was rebuilt from a folder."""
        return bool(getattr(self.service.store, "reconstructed", False))

    def _can_open_result(self, job: Optional[Job]) -> bool:
        # The browser lists the host's copy when nothing is here, so a job
        # needs only a directory on the host, not a download or a mirror.
        return bool(job and job.remote_dir) or self._has_local_result(job)

    def _has_local_result(self, job: Optional[Job]) -> bool:
        if job is None:
            return False
        if job.downloaded_files or (job.downloaded and job.remote_dir):
            return True
        host = self.service.store.hosts.get(job.host_id)
        mirror = host.mirrored_job_dir(job.remote_dir) if host and job.remote_dir else ""
        return bool(mirror and os.path.isdir(mirror))

    def _update_actions(self) -> None:
        from .ssh_terminal import supports_ssh

        job = self.selected_job()
        job_host = self.service.store.hosts.get(job.host_id) if job else None
        archived = self.viewing_archive()
        reconstructed = self.viewing_reconstructed() and not archived
        live = not archived and not reconstructed
        remote = bool(live and job and job.remote_dir)
        states = {
            "new": not reconstructed,
            "restore_host": live and bool(self.service.store.hosts),
            # Any list, the archive included: it writes beside the files and
            # leaves the list itself as it is.
            "write_records": self.model.rowCount() > 0,
            "ssh_terminal": any(supports_ssh(host) for host in self.service.store.hosts.values()),
            "file_browser": any(
                not host.is_job_server for host in self.service.store.hosts.values()
            ),
            "ssh_job_terminal": supports_ssh(job_host),
            "reload": live,
            "cancel": bool(live and job and job.is_active),
            "download": remote,
            "tail": remote,
            "tail_file": remote,
            "open": bool(
                not archived
                and (
                    (reconstructed and job and job.downloaded_files)
                    or (live and self._can_open_result(job))
                )
            ),
            "details": job is not None,
            "resubmit": bool(live and job and (job.input_files or job.preset)),
            "remove": not archived and job is not None,
            "save_as": not archived,
            "convert": not archived and self.service.store.can_convert_jobs(),
            "export_csv": not archived,
            "clear": not archived,
            "force": bool(live and job and not self.service.force_refusal(job)),
            "priority": bool(live and job and not self.service.priority_refusal(job)),
            "dependency": bool(live and job and not self.service.dependency_refusal(job)),
            "note": bool(live and job),
            "hold": bool(live and job and not self.service.hold_refusal(job, True)),
            "release": bool(live and job and not self.service.hold_refusal(job, False)),
            "recheck": bool(live and job and job.state == STATE_LOST),
        }
        for key, action in self.job_actions.items():
            action.setEnabled(bool(states.get(key, True) and key not in self._busy_actions))
        self._mark_double_click_target(job)
        self.btn_job_actions.setEnabled(job is not None)

    def _set_action_busy(self, key: str, busy: bool) -> None:
        if busy:
            self._busy_actions.add(key)
        else:
            self._busy_actions.discard(key)
        self._update_actions()

    # --- actions ------------------------------------------------------------

    def _launch_ssh(self, host, directory: str = "") -> None:
        from .ssh_terminal import launch_ssh_terminal

        try:
            launch_ssh_terminal(host, directory)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "SSH Terminal", str(exc))

    def _open_ssh_terminal(self) -> None:
        from .ssh_terminal import supports_ssh

        hosts = [host for host in self.service.store.host_list() if supports_ssh(host)]
        if not hosts:
            QMessageBox.information(self, "SSH Terminal", "Add an SSH host under Hosts first.")
            return
        host = self._choose_host("SSH Terminal", hosts, "last_ssh_terminal_host_id")
        if host is not None:
            self._launch_ssh(host)

    def _choose_host(self, title: str, hosts: list, pref: str):
        """The only host, or the one picked; None if the choice was cancelled."""
        host = hosts[0]
        if len(hosts) > 1:
            last_host = self.service.store.get_pref(pref, "")
            current = next((i for i, item in enumerate(hosts) if item.id == last_host), 0)
            labels = [f"{item.name} ({item.target}:{item.port})" for item in hosts]
            label, accepted = QInputDialog.getItem(self, title, "Host:", labels, current, False)
            if not accepted:
                return None
            host = hosts[labels.index(label)]
        self.service.store.set_pref(pref, host.id)
        return host

    def _open_job_ssh_terminal(self) -> None:
        from .ssh_terminal import supports_ssh

        job = self.selected_job()
        host = self.service.store.hosts.get(job.host_id) if job else None
        if supports_ssh(host):
            self._launch_ssh(host, job.remote_dir)

    def open_submit_dialog(
        self,
        files: Optional[List[str]] = None,
        name: str = "",
        host_id: str = "",
        preset: Optional[dict] = None,
        remote_dir: str = "",
        remote_input: str = "",
        batch: bool = False,
        handoff: bool = False,
    ) -> Optional[QDialog]:
        """Open a wizard and return it, or None when submitting is not possible.

        Not modal: a drop opens one per file, and a modal one would block the rest.
        """
        from .submit_dialog import SubmitDialog

        if self.viewing_reconstructed():
            # Also reached from a drop: a rebuilt list has nowhere to submit to.
            QMessageBox.information(
                self,
                "Job Manager",
                "This job list was rebuilt from a folder, so it is read only.\n\n"
                "Choose File > Default List to go back to your own list before submitting.",
            )
            return None
        if not self.service.store.hosts:
            QMessageBox.information(self, "Job Manager", "Add a host profile first (Hosts...).")
            self.open_hosts_dialog()
            if not self.service.store.hosts:
                return None
        dialog = SubmitDialog(self.service, self)
        # make_independent() drops the Qt parent, so nothing else holds a window
        # that is not in exec(): it would vanish as soon as this returned.
        self._submit_windows.append(dialog)
        dialog.finished.connect(lambda _result: self._forget_submit_window(dialog))
        if files or name or host_id or preset or remote_dir or handoff:
            dialog.prefill(
                files=files,
                name=name,
                host_id=host_id,
                preset=preset,
                remote_dir=remote_dir,
                remote_input=remote_input,
                batch=batch,
                handoff=handoff,
            )
        dialog.show()
        # A drop leaves the file manager in front.
        dialog.raise_()
        dialog.activateWindow()
        return dialog

    def open_submit_windows(self, files: List[str]) -> None:
        """One wizard per file, cascaded so that each can be seen."""
        if len(files) > MANY_SUBMIT_WINDOWS:
            confirm = QMessageBox.question(
                self, "Job Manager", f"Open {len(files)} submit windows, one per file?"
            )
            if confirm != QMessageBox.StandardButton.Yes:
                return
        first = None
        for offset, path in enumerate(files):
            dialog = self.open_submit_dialog(files=[path])
            if dialog is None:
                return
            if first is None:
                first = dialog.pos()
            else:
                dialog.move(first + QPoint(offset * 30, offset * 30))

    def _resubmit_selected(self) -> None:
        job = self.selected_job()
        if job is None:
            return
        missing = [path for path in job.input_files if not os.path.isfile(path)]
        if missing:
            QMessageBox.warning(
                self, "Resubmit", f"The original input is no longer on disk:\n{missing[0]}"
            )
            return
        if job.host_id not in self.service.store.hosts:
            # Prefill can't select a host that no longer exists; the wizard
            # would silently open on whichever host sorts first.
            confirm = QMessageBox.question(
                self,
                "Resubmit",
                f"The host profile '{job.host_name}' no longer exists.\n"
                "Resubmit against a different host?",
            )
            if confirm != QMessageBox.StandardButton.Yes:
                return
        dialog = self.open_submit_dialog(
            files=list(job.input_files),
            name=job.name,
            host_id=job.host_id,
            preset=job.preset or None,
            # A job that ran on work already staged on the host resubmits
            # against that same directory; there is no local input to send.
            remote_dir=job.remote_dir if job.remote_dir_provided else "",
            remote_input=job.remote_input,
        )
        if dialog is not None:
            dialog.txt_note.setText(job.note)

    def open_file_browser(self) -> None:
        """Choose a host, and browse every file under its remote root."""
        from .host_file_browser import HostFileBrowserDialog, browsable_hosts

        hosts = browsable_hosts(self.service)
        if not hosts:
            QMessageBox.information(self, "File Browser", "Add a host under Hosts first.")
            return
        host = self._choose_host("File Browser", hosts, "last_file_browser_host_id")
        if host is not None:
            self._show_file_chooser(HostFileBrowserDialog, host)

    def open_host_monitor(self) -> None:
        """Open the live host panel, or raise the one already up."""
        from . import HOST_MONITOR_WINDOW_KEY, get_context
        from .host_monitor import HostMonitorDialog, find_open
        from .window_utils import bring_to_front

        # One Host Monitor, whichever way it was opened. Extensions > Job
        # Manager > Host Monitor registers its window under this key; this
        # button used to keep its own, so both could be open at once, each
        # sampling every host over SSH.
        context = get_context()
        existing = self._host_monitor
        if existing is None and context is not None:
            existing = context.get_window(HOST_MONITOR_WINDOW_KEY)
        if existing is None:
            existing = find_open(self.service)
        if existing is not None:
            bring_to_front(existing)
            return
        dialog = HostMonitorDialog(self.service, parent=None)
        self._host_monitor = dialog
        dialog.finished.connect(lambda *_: setattr(self, "_host_monitor", None))
        if context is not None:
            context.register_window(HOST_MONITOR_WINDOW_KEY, dialog)
            dialog.finished.connect(
                lambda *_: context.register_window(HOST_MONITOR_WINDOW_KEY, None)
            )
        dialog.show()

    def open_hosts_dialog(self) -> None:
        from .hosts_dialog import HostsDialog

        dialog = HostsDialog(self.service, self)
        dialog.exec()

    def _refresh_now(self) -> None:
        if not self.service.poller.refresh_now():
            self._append_message("Refresh is rate limited; try again in a second.")

    def _reload_jobs(self) -> None:
        """Take in what another Job Manager instance changed on disk.

        Separate from Refresh Now, which asks the *hosts*: two windows share one
        job file and never see each other's writes until one of them re-reads
        it. Not rate limited -- this is a file read, not a login node. Job
        Server hosts are also asked for unfinished jobs submitted elsewhere
        (the web page, another computer): one request per server.
        """
        selected = self.selected_job()
        selected_id = selected.id if selected is not None else ""
        result = self.service.reload_jobs()
        self._append_message(result.summary())
        if selected_id:
            # jobs_changed resets the model, which drops the selection; put it
            # back so a reload does not lose the row the user was working on.
            self._select_job(selected_id)

        def imported(host_name: str, added: int) -> None:
            if added:
                self._append_message(
                    f"{host_name}: took in {added} job(s) submitted from elsewhere."
                )
                if selected_id:
                    self._select_job(selected_id)

        def failed(host_name: str, message: str) -> None:
            self._append_message(f"{host_name}: could not list its jobs: {message}")

        self.service.import_server_jobs(imported, failed, owner=self)

    def _select_job(self, job_id: str) -> None:
        """Re-select ``job_id`` if it is still in the table."""
        row = self.model.row_of(job_id)
        if row < 0:
            return
        index = self.proxy.mapFromSource(self.model.index(row, 0))
        if index.isValid():
            self.table.selectRow(index.row())

    def _cancel_selected(self) -> None:
        job = self.selected_job()
        if job is None:
            return
        dependents = [
            j for j in self.service.store.dependents_of(job.id, recursive=True) if j.is_active
        ]
        if not dependents:
            confirm = QMessageBox.question(
                self, "Cancel job", f"Cancel '{job.name}' ({job.remote_job_id}) on the host?"
            )
            if confirm == QMessageBox.StandardButton.Yes and self._has_credentials(job):
                self.service.cancel(job)
            return
        # A chain makes "cancel" ambiguous -- one job, or it and everything
        # queued behind it -- so ask outright rather than decide.
        box = QMessageBox(self)
        box.setWindowTitle("Cancel job")
        host = self.service.store.hosts.get(job.host_id)
        explanation = (
            "Cancel this one and let the rest run, or cancel the whole chain?"
            if host is not None and host.uses_remote_runner
            else "Cancel only this job, or cancel the whole chain? Jobs requiring "
            "its successful completion may remain blocked by the scheduler."
        )
        box.setText(
            f"'{job.name}' has {len(dependents)} job(s) queued behind it.\n\n" + explanation
        )
        this_one = box.addButton("Cancel this job", QMessageBox.ButtonRole.AcceptRole)
        whole_chain = box.addButton("Cancel the chain", QMessageBox.ButtonRole.DestructiveRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.exec()
        clicked = box.clickedButton()
        if clicked not in (this_one, whole_chain) or not self._has_credentials(job):
            return
        if clicked is whole_chain:
            # Behind first, so nothing starts by being released while the
            # chain is still being taken down.
            for dependent in reversed(dependents):
                self.service.cancel(dependent, release_dependents=False)
            self.service.cancel(job, release_dependents=False)
            return
        self.service.cancel(job)

    def _hold_selected(self, held: bool = True) -> None:
        job = self.selected_job()
        if job is None or not self._has_credentials(job):
            return
        key = "hold" if held else "release"
        self._set_action_busy(key, True)

        def done(current, updated):
            self._set_action_busy(key, False)
            if not updated:
                self._append_message("The job is no longer waiting in the queue")

        def failed(message):
            self._set_action_busy(key, False)
            self._append_message(message)

        self.service.set_hold(job, held, on_done=done, on_error=failed, owner=self)

    def _release_selected(self) -> None:
        self._hold_selected(False)

    def _note_selected(self) -> None:
        from .models import NOTE_MAX

        job = self.selected_job()
        if job is None:
            return
        host = self.service.store.hosts.get(job.host_id)
        shared = bool(host is not None and host.is_job_server and job.server_job_id)
        if shared and not self._has_credentials(job):
            return
        text, accepted = QInputDialog.getMultiLineText(
            self,
            "Job Note",
            "Free text kept with this job"
            + (", also shown on the Job Server to everyone signed in there:" if shared else ":"),
            job.note,
        )
        if not accepted or text == job.note:
            return
        if len(text) > NOTE_MAX:
            QMessageBox.warning(self, "Job Note", f"A note can be at most {NOTE_MAX} characters.")
            return
        # No owner: done() only updates the store, and a window closed meanwhile
        # must not leave the server's new note unrecorded here.
        self.service.set_note(job, text)

    def _priority_selected(self) -> None:
        from .models import MAX_PRIORITY, MIN_PRIORITY

        job = self.selected_job()
        if job is None:
            return
        if self.service.priority_refusal(job) or not self._has_credentials(job):
            return
        value, accepted = QInputDialog.getInt(
            self,
            "Job Priority",
            "Priority (higher runs first; equal values keep submission order):",
            job.priority,
            MIN_PRIORITY,
            MAX_PRIORITY,
        )
        if accepted:
            self.service.set_priority(job, value, owner=self)

    def _dependency_selected(self) -> None:
        from PySide6.QtWidgets import QCheckBox, QComboBox, QDialogButtonBox, QFormLayout, QLabel

        job = self.selected_job()
        if job is None:
            return
        if self.service.dependency_refusal(job) or not self._has_credentials(job):
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("Change After Job")
        form = QFormLayout(dialog)
        hint = QLabel(
            f"Wait for another job on {job.host_name} to finish before '{job.name}' starts. "
            "Choose None to clear the dependency."
        )
        hint.setWordWrap(True)
        form.addRow(hint)
        selector = QComboBox(dialog)
        selector.addItem("(None — start without waiting)", "")
        candidates = sorted(
            (
                other
                for other in self.service.store.jobs.values()
                if other.id != job.id
                and other.host_id == job.host_id
                and (other.server_job_id or other.remote_job_id)
            ),
            key=lambda item: (item.submitted_at or item.updated_at or 0.0, item.id),
            reverse=True,
        )
        selected_index = 0
        for other in candidates:
            label = f"{other.name} ({other.state}) — {other.id}"
            selector.addItem(label, other.id)
            if other.id == job.after_job_id:
                selected_index = selector.count() - 1
        selector.setCurrentIndex(selected_index)
        form.addRow("After job", selector)
        chain_any = QCheckBox("Continue even if the earlier job fails", dialog)
        chain_any.setChecked(bool(job.chain_any) if selected_index > 0 else False)

        def sync_chain():
            has_after = bool(selector.currentData())
            chain_any.setEnabled(has_after)
            if not has_after:
                chain_any.setChecked(False)

        selector.currentIndexChanged.connect(lambda _index: sync_chain())
        sync_chain()
        form.addRow("", chain_any)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            parent=dialog,
        )
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        chosen_id = str(selector.currentData() or "")
        after_job = self.service.store.jobs.get(chosen_id) if chosen_id else None
        self._set_action_busy("dependency", True)

        def done(_current, updated):
            self._set_action_busy("dependency", False)
            if not updated:
                self._append_message("The job is no longer waiting in the queue")

        def failed(message):
            self._set_action_busy("dependency", False)
            self._append_message(message)

        self.service.set_dependency(
            job,
            after_job,
            bool(chain_any.isChecked()) if after_job is not None else False,
            on_done=done,
            on_error=failed,
            owner=self,
        )

    def _force_selected(self) -> None:
        """Start the selected waiting job now, ahead of its host's queue."""
        job = self.selected_job()
        if job is None:
            return
        refusal = self.service.force_refusal(job)
        if refusal:
            QMessageBox.information(self, FORCE_ACTION_TEXT, refusal)
            return
        confirm = QMessageBox.question(
            self,
            FORCE_ACTION_TEXT,
            f"Start '{job.name}' now, ahead of the jobs waiting on {job.host_name}?\n\n"
            "It runs beside whatever is running there already, past the host's job "
            "limit and its core and memory budgets. Meant for a small, short job.",
        )
        if confirm != QMessageBox.StandardButton.Yes or not self._has_credentials(job):
            return
        self.service.force_run(job)

    def _recheck_selected(self) -> None:
        """Ask the host again about a job that was reported LOST."""
        job = self.selected_job()
        if job is None or job.state != STATE_LOST or not self._has_credentials(job):
            return
        self._append_message(f"Re-checking {job.name} on {job.host_name}...")
        self.service.recheck(job, on_done=self._show_recheck, owner=self)

    def _show_recheck(self, report: dict) -> None:
        state = report.get("state", STATE_LOST)
        lines = []
        if not report.get("changed"):
            lines.append(
                "Still no sign that it finished: there is no exit code for it on the "
                "host, neither the job's own nor one the helper queue recorded."
            )
        elif state in (STATE_DONE, STATE_FAILED):
            lines.append(
                f"The host does have an exit code for it ({report.get('rc')}), so it is "
                f"now {state}."
            )
        else:
            lines.append(f"It is still in the queue on the host: it is now {state}.")
        lines.append("")
        lines.append(f"Exit-code file: {report.get('sentinel') or '-'}")
        if report.get("runner_status"):
            lines.append(f"Helper queue's record: {report.get('runner_status')}")
        files = list(report.get("files") or [])
        if files:
            shown = ", ".join(files[:12]) + (
                f", and {len(files) - 12} more" if len(files) > 12 else ""
            )
            lines.append(f"In its directory: {shown}")
        else:
            lines.append("Its directory on the host is empty or gone.")
        QMessageBox.information(self, RECHECK_ACTION_TEXT, "\n".join(lines))

    def _has_credentials(self, job: Job) -> bool:
        """Prompt for this job's host password before any worker is dispatched."""
        host = self.service.store.hosts.get(job.host_id)
        if host is None:
            return True  # the service reports the missing profile itself
        return ensure_password(self.service, host, self)

    def _download_selected(self) -> None:
        """Show what is on the host and let the user pick which files, and
        into which folder. Nothing is fetched until they say so."""
        job = self.selected_job()
        if job is None or not self._has_credentials(job):
            return
        self._set_action_busy("download", True)
        self._append_message(f"Listing {job.remote_dir}...")

        def listed(names: list) -> None:
            self._set_action_busy("download", False)
            self._offer_download(job, names)

        def failed(message: str) -> None:
            self._set_action_busy("download", False)
            self._append_message(message)

        self.service.list_remote_results(job, listed, failed, owner=self)

    def _offer_download(self, job: Job, names: list) -> None:
        from .download_dialog import DownloadDialog
        from .runner import is_plugin_file, likely_outputs, select_files

        matched = [
            name
            for name in select_files(names, job.fetch_globs or [])
            # Offered, never pre-ticked: `*.log` matches Gaussian's own output
            # too, and ticking the wrapper's log would defeat the point.
            if not is_plugin_file(name, job.log_file)
        ]
        suggested = not matched
        if suggested:
            matched = likely_outputs(names, job.log_file)
        dialog = DownloadDialog(
            job.name,
            names,
            matched,
            job.local_dir or self.service.store.download_root(),
            f"Job Manager {PLUGIN_VERSION} - Download {job.name}",
            self,
            suggested=suggested,
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        chosen = dialog.chosen()
        folder = dialog.folder()
        if not chosen or not folder:
            return
        self.service.download(job, into=folder, names=chosen)

    def _double_click_action(self, job) -> str:
        """The action a double-click on ``job`` runs: details, open, tail or ""."""
        if job is None:
            return ""
        display = self.model.display_state(job)
        # A Job Server job shown QUEUED has not started either; an SSH job
        # shown QUEUED has a live wrapper to tail, so only the former joins
        # the waiting set here.
        if display in (
            STATE_NEW,
            STATE_UPLOADING,
            STATE_SUBMITTED,
            STATE_PENDING,
            STATE_HELD,
            STATE_BLOCKED,
        ) or (display == STATE_QUEUED and job.server_job_id):
            return "details"
        if job.is_terminal and self.job_actions["open"].isEnabled():
            return "open"
        if self.job_actions["tail"].isEnabled():
            return "tail"
        return ""

    def _open_double_clicked(self) -> None:
        """Show waiting-job details, running logs, or finished-job results."""
        target = self._double_click_action(self.selected_job())
        if target == "details":
            self._show_details()
        elif target == "open":
            self._open_selected_result()
        elif target == "tail":
            self._tail_selected()

    def _mark_double_click_target(self, job) -> None:
        """Tint the button a double-click would press, so the row says what it does."""
        target = self._double_click_action(job)
        for key, button in (
            ("details", self.btn_details),
            ("open", self.btn_open),
            ("tail", self.btn_tail),
        ):
            marked = key == target
            if bool(button.property("doubleClickTarget")) != marked:
                button.setProperty("doubleClickTarget", marked)
                # A dynamic property is only read by the style sheet on a re-polish.
                button.style().unpolish(button)
                button.style().polish(button)

    def _tail_selected(self) -> None:
        job = self.selected_job()
        if job is None or not self._has_credentials(job):
            return
        from .models import BACKEND_OPENSSH
        from .text_dialog import TextDialog

        host = self.service.store.hosts.get(job.host_id)
        auto_interval = 10 if (host and host.backend == BACKEND_OPENSSH) else 5

        if self._tail_dialog is None or gone(self._tail_dialog):
            self._tail_dialog = TextDialog(
                f"Job Manager {PLUGIN_VERSION} - {job.name}: {job.log_file}",
                "Reading...",
                self,
                on_refresh=lambda: self.service.tail(job),
                auto_interval=auto_interval,
                store=self.service.store,
                save_name=os.path.basename(job.log_file or ""),
            )

            # Cleared on close so the next tail builds a live window rather
            # than writing into a destroyed one.
            self._tail_dialog.finished.connect(self._clear_tail_dialog)
            self.service.shutting_down.connect(self._tail_dialog.close)
            self._tail_dialog.present()
        else:
            # Both title and refresh callback, so auto-refresh follows the
            # newly selected job rather than the old one.
            self._tail_dialog.setWindowTitle(
                f"Job Manager {PLUGIN_VERSION} - {job.name}: {job.log_file}"
            )
            self._tail_dialog.set_refresh(lambda: self.service.tail(job))
            self._tail_dialog.raise_()
            self._tail_dialog.activateWindow()
        self.service.tail(job)

    def _tail_specific_file(self) -> None:
        job = self.selected_job()
        if job is None or not self._has_credentials(job):
            return

        self._append_message(f"Listing remote files for {job.name}...")

        def on_files_listed(names: list) -> None:
            if not self.isVisible():
                return
            filtered = [n for n in names if n and not n.startswith(".")]
            if not filtered:
                filtered = [job.log_file or "job.log"]

            from .runner import primary_output
            from .tail_file_dialog import TailFileDialog

            # The calculation's own output, never the wrapper's log -- that is
            # what the Log button already opens. Still in the list, since
            # asking for it deliberately is allowed; just not preselected.
            dialog = TailFileDialog(
                job.name,
                filtered,
                default_file=primary_output(filtered, job.log_file or ""),
                log_file=job.log_file or "",
                title=f"Job Manager {PLUGIN_VERSION} - Tail Specific File: {job.name}",
                parent=self,
            )
            if dialog.exec() == QDialog.DialogCode.Accepted:
                chosen = dialog.chosen()
                if chosen:
                    self._open_tail_for_file(job, chosen)

        def on_list_error(msg: str) -> None:
            if not self.isVisible():
                return
            chosen, ok = QInputDialog.getText(
                self,
                "Tail Specific File",
                f"Enter filename to tail in {job.remote_dir}:",
                text=job.log_file or "",
            )
            if ok and chosen.strip():
                self._open_tail_for_file(job, chosen.strip())

        self.service.list_remote_results(job, on_files_listed, on_list_error, owner=self)

    def _open_tail_for_file(self, job: Job, filename: str) -> None:
        from .models import BACKEND_OPENSSH
        from .text_dialog import TextDialog

        host = self.service.store.hosts.get(job.host_id)
        auto_interval = 10 if (host and host.backend == BACKEND_OPENSSH) else 5

        dialog = TextDialog(
            f"Job Manager {PLUGIN_VERSION} - {job.name}: {filename}",
            "Reading...",
            self,
            on_refresh=lambda: self._refresh_tail_file(job, filename, dialog),
            auto_interval=auto_interval,
            store=self.service.store,
            save_name=os.path.basename(filename or ""),
        )
        self._detail_dialogs.append(dialog)
        self.service.shutting_down.connect(dialog.close)
        dialog.finished.connect(
            lambda *_: (
                self._detail_dialogs.remove(dialog) if dialog in self._detail_dialogs else None
            )
        )
        dialog.present()
        self._refresh_tail_file(job, filename, dialog)

    def _refresh_tail_file(self, job: Job, filename: str, dialog: Any) -> None:
        def on_done(text: str) -> None:
            try:
                dialog.set_text(text)
            except RuntimeError:
                pass

        def on_err(msg: str) -> None:
            try:
                dialog.set_text(f"Could not tail {filename}: {msg}")
            except RuntimeError:
                pass

        self.service.tail_file(job, filename, on_done=on_done, on_error=on_err, owner=dialog)

    def _show_details(self) -> None:
        """Everything recorded about this job, including the script that ran."""
        job = self.selected_job()
        if job is None:
            return

        from .details_dialog import JobDetailsDialog

        dialog = JobDetailsDialog(
            self.service,
            job,
            self._describe(job),
            f"Job Manager {PLUGIN_VERSION} - {job.name}",
            self,
            read_only=self.viewing_archive() or self.viewing_reconstructed(),
            describe=self._describe,
        )
        dialog.show()
        # Held so Python does not collect the window the moment this returns.
        self._detail_dialogs.append(dialog)
        # finished can arrive more than once for one window; a second
        # remove() raised ValueError out of a Qt slot, reported as a crash.
        dialog.finished.connect(lambda *_: self._forget_detail(dialog))

    def _forget_detail(self, dialog) -> None:
        """Drop a closed details window, however many times we are told."""
        if dialog in self._detail_dialogs:
            self._detail_dialogs.remove(dialog)

    def _describe(self, job: Job) -> str:
        """The saved job and submit snapshot, followed by its generated script."""
        host = self.service.store.hosts.get(job.host_id)
        predecessor = self.service.store.jobs.get(job.after_job_id)
        display_state = self.model.display_state(job)
        now = time.time()
        rows = [
            ("Name", job.name),
            ("Job id", job.id),
            ("Job number", job.number),
            ("State", display_state),
            ("Recorded state", job.state),
            ("Exit code", job.rc),
            ("Host", job.host_name or (host.name if host else "(profile removed)")),
            ("Host id", job.host_id),
            ("Scheduler", job.scheduler),
            ("Queue id", job.remote_job_id),
            ("Priority", job.priority),
            ("Note", job.note),
            ("Note history", _note_history_lines(job)),
            ("Last error", job.last_error),
            ("", ""),
            ("", "--- scheduling ---"),
            ("Manual hold", job.state == STATE_HELD),
            ("Hold reasons", hold_reasons(job, self.service.store.jobs)),
            ("Force run", job.force_run),
            ("Force chain", bool(job.force_run and job.after_job_id)),
            (
                "After job",
                f"{predecessor.name or 'job'} ({job.after_job_id})"
                if predecessor is not None
                else job.after_job_id,
            ),
            ("After queue id", predecessor.remote_job_id if predecessor is not None else ""),
            (
                "After state",
                predecessor.state
                if predecessor is not None
                else ("not in current job list" if job.after_job_id else ""),
            ),
            ("Chain on any result", job.chain_any),
            (
                "Wait condition",
                ("completion (success or failure)" if job.chain_any else "successful completion")
                if job.after_job_id
                else "",
            ),
            ("Scheduled start", format_stamp(job.start_after)),
            ("", ""),
            ("", "--- timing ---"),
            ("Submitted", format_stamp(job.submitted_at)),
            ("Started", format_stamp(job.started_at)),
            ("Updated", format_stamp(job.updated_at)),
            ("Finished", format_stamp(job.finished_at)),
            ("Queue wait", format_duration(job.waiting(now))),
            ("Run time", format_duration(job.elapsed(now))),
            ("", ""),
            ("", "--- files and downloads ---"),
            ("Remote directory", job.remote_dir),
            ("Provided directory", job.remote_dir_provided),
            ("Remote input", job.remote_input),
            ("Script file", job.script_name or "(scheduler default)"),
            ("Completion sentinel", job.sentinel_name or "(default)"),
            ("Job record", _record_name(job)),
            ("Log file", job.log_file),
            ("Input files", job.input_files),
            ("Results folder", job.local_dir),
            ("Fetch patterns", job.fetch_globs),
            ("Auto download", job.auto_download),
            ("Downloaded", job.downloaded),
            ("Downloaded files", job.downloaded_files),
        ]
        if display_state in (
            STATE_NEW,
            STATE_UPLOADING,
            STATE_SUBMITTED,
            STATE_PENDING,
            STATE_HELD,
            STATE_BLOCKED,
        ) or (display_state == STATE_QUEUED and job.server_job_id):
            rows.insert(
                4, ("Waiting", "This job has not started yet; its log and results may not exist.")
            )
        server_fields = (
            ("Server job id", job.server_job_id),
            ("Server id", job.server_id),
            ("Owner user id", job.owner_user_id),
            ("Execution OS", job.execution_os),
            ("Last server state", job.last_server_state),
        )
        if job.state == STATE_PENDING and job.server_queue_ahead >= 0:
            server_fields += (("Queue position", queue_position(job.server_queue_ahead)),)
        if any(value for _, value in server_fields) or (host is not None and host.is_job_server):
            rows += [("", ""), ("", "--- Job Server ---"), *server_fields]
        preset = job.preset or {}
        if preset:
            labels = (
                ("id", "Preset id"),
                ("name", "Preset name"),
                ("host_id", "Preset host id"),
                ("command_template", "Command template"),
                ("queue", "Queue / partition"),
                ("account", "Account"),
                ("walltime", "Walltime"),
                ("nodes", "Nodes"),
                ("ntasks", "Tasks"),
                ("cpus_per_task", "CPUs per task"),
                ("memory", "Memory"),
                ("priority", "Preset priority"),
                ("modules", "Modules"),
                ("pre_commands", "Pre-commands"),
                ("extra_directives", "Extra directives"),
                ("submit_options", "Submit options"),
                ("fetch_globs", "Preset fetch patterns"),
                ("auto_download", "Preset auto download"),
            )
            rows += [("", ""), ("", "--- submission preset ---")]
            rows += [(label, preset.get(key)) for key, label in labels]
            known = {key for key, _ in labels}
            rows += [(f"Preset {key}", value) for key, value in preset.items() if key not in known]
        if host is not None:
            rows += [
                ("", ""),
                ("", "--- current host profile ---"),
                ("Host target", host.target),
                ("Host backend", host.backend),
                ("Host scheduler", host.scheduler),
                ("Host job root", host.remote_root),
                ("Concurrency mode", host.concurrency_mode),
                ("Concurrent jobs limit", host.max_concurrent),
                ("Detect resources", host.runner_detect),
                ("Runner cores", host.runner_cores),
                ("Runner memory (MB)", host.runner_memory_mb),
                ("Reads login files", host.load_profile),
                ("Login commands", host.login_commands),
                ("Host submit options", host.submit_options),
            ]

        def value_text(value):
            if value is None or value == "":
                return "-"
            if isinstance(value, bool):
                return "yes" if value else "no"
            if isinstance(value, (list, tuple)):
                return ", ".join(str(item) for item in value) or "-"
            if isinstance(value, dict):
                return json.dumps(value, ensure_ascii=False, sort_keys=True)
            return str(value)

        width = max(len(label) for label, _ in rows)
        lines = [
            f"{label.ljust(width)}  {value_text(value)}" if label else value
            for label, value in rows
        ]
        lines += ["", "--- script ---", job.command or "(not recorded)"]
        return "\n".join(lines)

    def _forget_submit_window(self, dialog) -> None:
        """Drop a closed submit window, however many times we are told."""
        if dialog in self._submit_windows:
            self._submit_windows.remove(dialog)

    def _remove_selected(self) -> None:
        job = self.selected_job()
        if job is None:
            return
        confirm = QMessageBox.question(
            self,
            "Remove job",
            f"Remove '{job.name}' from the list?\nNothing is deleted on the cluster or on disk.",
        )
        if confirm == QMessageBox.StandardButton.Yes:
            self.service.remove_job(job.id)

    def _export(self, extension: str) -> None:
        """Save As SQLite/legacy JSON, or export a CSV report."""
        store = self.service.store
        if not store.jobs and extension == ".csv":
            self._append_message("Nothing to export: the job list is empty.")
            return
        label = "CSV" if extension == ".csv" else "job list"
        default = os.path.join(
            store.download_root(),
            f"moleditpy_jobs_{time.strftime('%Y%m%d')}{extension if extension == '.csv' else ''}",
        )
        filters = (
            f"CSV (*{extension});;All files (*)"
            if extension == ".csv"
            else f"{DATABASE_FILTER};;{LEGACY_LIST_FILTER}"
        )
        path, selected_filter = QFileDialog.getSaveFileName(
            self,
            f"Save the {label}",
            default,
            filters,
        )
        if not path:
            return
        if not os.path.splitext(path)[1]:
            path += LEGACY_JOB_EXTENSION if selected_filter == LEGACY_LIST_FILTER else extension
        try:
            # Chosen as a CSV report: a name like report.txt must not turn it
            # into a JSON job list.
            store.export_jobs(path, as_csv=extension == ".csv")
        except OSError as exc:
            QMessageBox.warning(self, "Export", f"Could not write {path}:\n{exc}")
            return
        self._append_message(f"Exported {len(store.jobs)} job(s) to {path}")

    def _convert_job_list(self) -> None:
        store = self.service.store
        if self.viewing_archive() or not store.can_convert_jobs():
            return
        confirm = QMessageBox.question(
            self,
            "Convert job list",
            f"Convert {os.path.basename(store.jobs_path)} to {JOB_EXTENSION}?\n\n"
            "The original file will be preserved in the archive folder. "
            "Tracking will continue in the new database. Close other windows "
            "using this legacy list before converting.",
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return
        try:
            target, archive = store.convert_jobs()
        except OSError as exc:
            QMessageBox.warning(self, "Convert job list", str(exc))
            return
        self.service.jobs_changed.emit()
        self.service.poller.start()
        self._update_active_file()
        self._update_actions()
        self._append_message(f"Converted to {target}. Original archived at {archive}")

    def _open_job_list_file(self) -> None:
        """Open a job list from anywhere, not only from the archive folder."""
        start = self.service.store.directory
        path, _ = QFileDialog.getOpenFileName(self, "Open a job list", start, JOB_LIST_FILTER)
        if path:
            self.open_job_list(path)

    def _rebuild_from_folder(self) -> None:
        """Make a job list out of results already on disk, for calculations
        this plugin never saw. Marked reconstructed; nothing in it can be
        submitted or polled."""
        start = (
            self.service.store.get_pref("last_rebuild_dir", "")
            or self.service.store.download_root()
        )
        folder = QFileDialog.getExistingDirectory(self, "Rebuild a job list from a folder", start)
        if not folder:
            return
        self.service.store.set_pref("last_rebuild_dir", folder)
        self._set_action_busy("rebuild", True)
        self._append_message(f"Reading {folder}...")

        from .folder_scan import scan_folder

        hosts = dict(self.service.store.hosts)

        def work():
            # On a worker: a network-share folder takes real time to walk.
            return scan_folder(folder, hosts=hosts)

        def done(result) -> None:
            self._set_action_busy("rebuild", False)
            self._use_rebuilt_list(folder, result)

        def failed(message: str) -> None:
            self._set_action_busy("rebuild", False)
            QMessageBox.warning(self, "Rebuild from folder", f"Could not read {folder}:\n{message}")

        run_async(self.service.pool, work, on_success=done, on_error=failed, owner=self)

    def _jobs_for_records(self):
        """The selected jobs, or every job shown when none is selected."""
        model = self.table.selectionModel()
        rows = model.selectedRows() if model else []
        jobs = [self.model.job_at(self.proxy.mapToSource(row).row()) for row in rows]
        jobs = [job for job in jobs if job is not None]
        if jobs:
            return jobs, True
        everything = [self.model.job_at(row) for row in range(self.model.rowCount())]
        return [job for job in everything if job is not None], False

    def _write_job_records(self) -> None:
        from .write_records_dialog import WriteRecordsDialog

        jobs, selected = self._jobs_for_records()
        if not jobs:
            return
        store = self.service.store
        dialog = WriteRecordsDialog(
            len(jobs), selected, str(store.get_pref("last_records_dir", "") or ""), self
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        other = dialog.other_dir()
        if other:
            store.set_pref("last_records_dir", other)
        self._set_action_busy("write_records", True)
        self._append_message(f"Writing records for {len(jobs)} job(s)...")

        def done(counts) -> None:
            self._set_action_busy("write_records", False)
            parts = [
                f"{counts['local']} in results folders" if counts["local"] else "",
                f"{counts['remote']} on hosts" if counts["remote"] else "",
                f"{counts['other']} in the chosen folder's job folders" if counts["other"] else "",
                f"{counts['unmatched']} unmatched, written in the chosen folder itself"
                if counts["unmatched"]
                else "",
                f"{counts['failed']} could not be written" if counts["failed"] else "",
                f"{counts['skipped']} had nowhere to go" if counts["skipped"] else "",
            ]
            self._append_message("Job records: " + ("; ".join(p for p in parts if p) or "none"))

        def failed(message: str) -> None:
            self._set_action_busy("write_records", False)
            QMessageBox.warning(self, "Write Job Records", message)

        self.service.write_records(
            jobs,
            dialog.chk_hosts.isChecked(),
            done,
            failed,
            owner=self,
            to_results=dialog.chk_results.isChecked(),
            other_dir=other,
        )

    def _restore_from_host(self) -> None:
        """Ask one host for every job it has a record of and take them in."""
        from PySide6.QtWidgets import QInputDialog

        hosts = sorted(
            (host for host in self.service.store.hosts.values() if host.enabled),
            key=lambda host: host.name.lower(),
        )
        if not hosts:
            QMessageBox.information(self, "Restore from host", "There is no host to ask.")
            return
        names = [host.name for host in hosts]
        name, accepted = QInputDialog.getItem(
            self,
            "Restore from host",
            "Take back the jobs this host still has a record of.\n"
            "Jobs already in the list are left as they are; finished jobs come\n"
            "back finished, without notifications or downloads.\n\nHost:",
            names,
            0,
            False,
        )
        if not accepted:
            return
        host = hosts[names.index(name)]
        self._set_action_busy("restore_host", True)
        self._append_message(f"Looking for job records on {host.name}...")

        def done(added: int, found: int) -> None:
            self._set_action_busy("restore_host", False)
            self._append_message(
                f"{host.name}: restored {added} job(s)"
                + (f"; {found - added} already listed" if found > added else "")
                if found
                else f"{host.name}: no job records found"
            )

        def failed(message: str) -> None:
            self._set_action_busy("restore_host", False)
            QMessageBox.warning(self, "Restore from host", f"{host.name}:\n{message}")

        self.service.restore_from_host(host, done, failed, owner=self)

    def _use_rebuilt_list(self, folder: str, result) -> None:
        """Write what the scan found and switch the table to it."""
        from .folder_scan import summarise

        if not result.jobs:
            QMessageBox.information(
                self,
                "Rebuild from folder",
                f"No calculation outputs were found under:\n{folder}",
            )
            return
        counts = summarise(result)
        store = self.service.store
        # Saved beside the results it describes, so moving the folder takes
        # the list along and reopening it there needs no rescan.
        name = f"rebuilt_{time.strftime('%Y%m%d_%H%M%S')}{JOB_EXTENSION}"
        path = os.path.join(folder, name)
        try:
            store.write_job_list(path, result.jobs, reconstructed=True)
        except OSError as exc:
            # A read-only share is an ordinary place to find results.
            path = os.path.join(store.directory, name)
            try:
                store.write_job_list(path, result.jobs, reconstructed=True)
            except OSError:
                QMessageBox.warning(
                    self, "Rebuild from folder", f"Could not write the job list:\n{exc}"
                )
                return
        truncated = (
            f"\n\nOnly the first {result.files_seen} files were read; narrow the folder for the rest."
            if result.truncated
            else ""
        )
        confirm = QMessageBox.question(
            self,
            "Rebuild from folder",
            f"Found {counts['jobs']} calculation(s) and {counts['files']} output file(s), "
            f"saved as {os.path.basename(path)} in that folder.\n\n"
            "Open it now? It is read only: results can be opened from it, but "
            "nothing in it can be submitted, cancelled or polled." + truncated,
        )
        if confirm != QMessageBox.StandardButton.Yes:
            self._append_message(f"Rebuilt list saved to {path}")
            return
        try:
            count = store.use_jobs_file(path)
        except OSError as exc:
            QMessageBox.warning(self, "Rebuild from folder", f"{exc}\n\nIt is saved as {path}.")
            return
        self._exit_archive()
        self.service.jobs_changed.emit()
        self.service.poller.start()
        self._update_active_file()
        self._update_actions()
        self._append_message(f"Rebuilt {count} job(s) from {folder}")

    def _load_archive(self) -> None:
        """Show a previously cleared list, read only."""
        store = self.service.store
        directory = store.archive_dir()
        if not os.path.isdir(directory):
            QMessageBox.information(
                self,
                "Load archive",
                f"There are no archives yet. Clearing the job list writes one here:\n{directory}",
            )
            return
        path, _ = QFileDialog.getOpenFileName(
            self, "Open an archived job list", directory, JOB_LIST_FILTER
        )
        if path:
            self.open_job_list(path)

    def open_job_list(self, path: str) -> bool:
        """Open a job list: read-only if the file says it is archived (the
        flag travels with the file, so a cleared list stays history)."""
        store = self.service.store
        jobs, archived = store.read_job_list(path)
        empty_database = False
        if not jobs and job_database.is_database(path):
            try:
                empty_database = job_database.read_document(path).get("jobs") == []
            except OSError:
                pass
        if not jobs and not empty_database:
            QMessageBox.warning(self, "Open job list", f"No jobs could be read from:\n{path}")
            return False
        if archived:
            return self._show_archive(path, jobs)
        return self._use_job_list(path, jobs)

    def _use_job_list(self, path: str, jobs: List[Job]) -> bool:
        """Switch the live table to this file for the rest of the session."""
        store = self.service.store
        confirm = QMessageBox.question(
            self,
            "Open job list",
            f"Use {os.path.basename(path)} ({len(jobs)} jobs) as the current job list?\n\n"
            "Tracking, polling and every later change go to this file until "
            "MoleditPy is restarted. Your usual list is not modified.",
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return False
        try:
            count = store.use_jobs_file(path)
        except OSError as exc:
            QMessageBox.warning(self, "Open job list", str(exc))
            return False
        # Leave the read-only view, or the table keeps showing the archive
        # while tracking and saving have already moved on.
        self._exit_archive()
        self.service.jobs_changed.emit()
        self.service.poller.start()
        self._update_active_file()
        self._append_message(f"Now using {path} ({count} jobs)")
        return True

    def _use_default_job_list(self) -> None:
        """Back to the usual job list."""
        store = self.service.store
        try:
            store.use_jobs_file("")
        except OSError as exc:
            QMessageBox.warning(self, "Job Manager", str(exc))
            return
        self._exit_archive()
        self.service.jobs_changed.emit()
        self.service.poller.start()
        self._update_active_file()
        self._append_message("Back to the default job list")

    def _update_active_file(self) -> None:
        """Say which list is in use whenever it is not the usual one."""
        store = self.service.store
        if store.using_default_jobs_file():
            self._set_base_title(f"Job Manager {PLUGIN_VERSION} - Job Monitor")
            self.lbl_active_file.setVisible(False)
            self.btn_default_file.setVisible(False)
            return
        self._set_base_title(f"Job Manager {PLUGIN_VERSION} - {os.path.basename(store.jobs_path)}")
        if self.viewing_reconstructed():
            self.lbl_active_file.setText(
                f"<b>Rebuilt from a folder</b> — {escape(str(store.jobs_path))}. Read only: these "
                "calculations were found on disk, not submitted from here, so nothing "
                "in this list can be submitted, cancelled or polled."
            )
        else:
            self.lbl_active_file.setText(
                f"Working in <b>{escape(str(store.jobs_path))}</b> for this session. "
                "Restarting comes back to the usual list."
            )
        self.lbl_active_file.setVisible(True)
        self.btn_default_file.setVisible(True)

    def _show_archive(self, path: str, jobs: List[Job]) -> bool:
        """Display an archived list read-only."""
        store = self.service.store
        directory = store.archive_dir()
        self._archive_path = path
        self.model.show_archive(jobs)
        self.lbl_archive.setText(
            f"Viewing <b>{escape(os.path.basename(path))}</b> ({len(jobs)} jobs) — this list is "
            "marked archived, so it is read only. To delete archives permanently, "
            f"open {directory}"
        )
        self.lbl_archive.setVisible(True)
        self.btn_back.setVisible(True)
        self._update_actions()
        self._append_message(f"Viewing {os.path.basename(path)} (read only)")
        return True

    def _exit_archive(self) -> None:
        """Back to the live job list."""
        self._archive_path = ""
        self.model.show_archive(None)
        self.lbl_archive.setVisible(False)
        self.btn_back.setVisible(False)
        self._update_actions()

    def _clear_jobs(self) -> None:
        """Empty the table, keeping a dated copy of what was in it."""
        store = self.service.store
        if not store.jobs:
            return
        active = len(store.active_jobs())
        warning = (
            f"\n\n{active} of them are still active: clearing stops tracking them, "
            "but does not cancel anything on the cluster."
            if active
            else ""
        )
        confirm = QMessageBox.question(
            self,
            "Clear job list",
            f"Remove all {len(store.jobs)} job(s) from the list?\n"
            f"The current list is saved to {store.archive_dir()} first.{warning}",
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return
        try:
            archived, count = store.clear_jobs()
        except OSError as exc:
            QMessageBox.warning(self, "Clear job list", str(exc))
            return
        self.service.jobs_changed.emit()
        self._append_message(f"Cleared {count} job(s); archived to {archived}")

    def _open_selected_result(self) -> None:
        job = self.selected_job()
        if job is None:
            return
        # With nothing here, the browser goes straight to the host.
        if not self._has_local_result(job) and not self._has_credentials(job):
            return
        from .output_file_dialog import OutputFileSelectorDialog

        # Normalised before the duplicate check, so one file listed two ways
        # counts once -- and a single result opens without the chooser.
        existing_local: List[str] = []
        for path in job.downloaded_files or []:
            path = os.path.normpath(path) if path else ""
            if path and os.path.isfile(path) and path not in existing_local:
                existing_local.append(path)

        if len(existing_local) == 1 and not job.remote_dir:
            self.open_result_files(existing_local)
            return

        self._show_file_chooser(OutputFileSelectorDialog, job)

    def _show_file_chooser(self, dialog_class, subject) -> None:
        """Open a file browser of a job or a host, wired to this window's viewers."""
        dialog = dialog_class(
            self.service,
            subject,
            parent=self,
            on_open_callback=lambda path: self.open_result_files([path]),
            on_text_callback=lambda path: self.show_text_file(
                path,
                on_opened=lambda: (
                    dialog.accept() if not gone(dialog) and dialog.isVisible() else None
                ),
            ),
        )
        self._detail_dialogs.append(dialog)
        dialog.finished.connect(
            lambda *_: (
                self._detail_dialogs.remove(dialog) if dialog in self._detail_dialogs else None
            )
        )
        dialog.show()

    def _on_results_ready(self, job_id: str, paths: list) -> None:
        # Per job, ticked in the submit wizard. A job from before the choice
        # existed has no entry and is not opened.
        job = self.service.store.jobs.get(job_id)
        if job is None or not (job.preset or {}).get("open_result"):
            return
        # A download now lists the job's own input as present; it is not a result.
        inputs = {os.path.normcase(os.path.normpath(p)) for p in job.input_files or [] if p}
        results = [p for p in paths if os.path.normcase(os.path.normpath(p)) not in inputs]
        if results:
            self.open_result_files(results)

    def _log_name_for(self, paths: List[str]) -> str:
        """The wrapper log of whichever job these paths belong to, if known."""
        wanted = {os.path.normpath(p) for p in paths or []}
        for job in self.service.store.jobs.values():
            if wanted & {os.path.normpath(p) for p in (job.downloaded_files or [])}:
                return job.log_file
        return ""

    def open_result_files(self, paths: List[str]) -> bool:
        """Hand the most interesting downloaded file to the host application."""
        target = pick_primary_result(paths, self._log_name_for(paths))
        if not target:
            return False
        if is_text_file(target):
            return self.show_text_file(target)
        from . import get_context

        if open_in_host(target):
            self._append_message(f"Opened {os.path.basename(target)}")
            return True
        elif get_context() is None:
            # Run on its own there is no MoleditPy to hand it to; saying only
            # "Downloaded" read as the Open button having done nothing.
            self._append_message(f"No MoleditPy in this process to open it in; it is at {target}")
        else:
            self._append_message(f"Downloaded {target}")

        return False

    def show_text_file(self, path: str, on_opened=None) -> bool:
        """A file as plain text, in a window of this plugin's own."""
        try:
            dialog = show_text_window(path, self, on_opened=on_opened)
        except OSError as exc:
            self._append_error(f"Could not read {path}: {exc}")
            return False
        self._detail_dialogs.append(dialog)
        dialog.finished.connect(
            lambda *_: (
                self._detail_dialogs.remove(dialog) if dialog in self._detail_dialogs else None
            )
        )
        self._append_message(f"Opened {os.path.basename(path)}")
        return True

    # --- drag and drop ------------------------------------------------------

    def _dropped_job_list(self, event) -> str:
        """The path of a single dropped job list, or "" if that is not what it is."""
        mime = event.mimeData()
        if not mime.hasUrls():
            return ""
        urls = [url for url in mime.urls() if url.isLocalFile()]
        if len(urls) != 1:
            return ""
        path = urls[0].toLocalFile()
        if not path.lower().endswith(JOB_LIST_EXTENSIONS):
            return ""
        # toLocalFile() returns forward slashes on Windows; normalise once.
        return os.path.normpath(path)

    @staticmethod
    def _dropped_input_files(event) -> List[str]:
        """Local files that are not a job list, i.e. things to submit.

        Input extensions are not registered with the host application-wide:
        that would take ``.inp``/``.xyz`` away from being *opened* on the
        main window.
        """
        mime = event.mimeData()
        if not mime.hasUrls():
            return []
        paths = [url.toLocalFile() for url in mime.urls() if url.isLocalFile()]
        return [
            os.path.normpath(path)
            for path in paths
            if path and os.path.isfile(path) and not path.lower().endswith(JOB_LIST_EXTENSIONS)
        ]

    def dragEnterEvent(self, event) -> None:
        if self._dropped_job_list(event) or self._dropped_input_files(event):
            accept_drop_as_copy(event)
        else:
            event.ignore()

    dragMoveEvent = dragEnterEvent

    def dropEvent(self, event) -> None:
        path = self._dropped_job_list(event)
        if path:
            if not accept_drop_as_copy(event):
                return
            # Never run a modal dialog inside dropEvent: the drag source waits
            # for the drop to return, so Explorer froze until the dialog closed.
            QTimer.singleShot(0, lambda: self.open_job_list(path))
            return
        # Anything else that is a real file opens the wizard prefilled.
        files = self._dropped_input_files(event)
        if not files:
            event.ignore()
            return
        if not accept_drop_as_copy(event):
            return
        # Several files dropped plainly get a window each, so each can have its
        # own command; hold Shift to keep them as one job.
        if len(files) > 1 and not event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
            QTimer.singleShot(0, lambda: self.open_submit_windows(files))
            return
        from .input_names import primary_first

        files = primary_first(files)
        QTimer.singleShot(0, lambda: self.open_submit_dialog(files=files))

    # --- the task bar and the title ------------------------------------------

    def _attach_presence(self) -> None:
        """Counts in the title, progress and buttons on the task bar button."""
        from . import presence, win_taskbar

        self._presence = presence.current()
        style = self.style()
        pixmap = style.StandardPixmap
        self._taskbar = win_taskbar.WindowTaskbar(
            self,
            [
                (1, style.standardIcon(pixmap.SP_BrowserReload), "Refresh now", self._refresh_now),
                (2, style.standardIcon(pixmap.SP_FileIcon), "New job", self._new_job_from_taskbar),
                (
                    3,
                    style.standardIcon(pixmap.SP_ComputerIcon),
                    "Host monitor",
                    self.open_host_monitor,
                ),
            ],
        )
        if self._presence is not None:
            self._presence.add_title_listener(self._show_counts)
            self._presence.add_window(self._taskbar)
        else:
            self._show_counts(presence.count_jobs(self.service.store))

    def _detach_presence(self) -> None:
        current = getattr(self, "_presence", None)
        if current is not None:
            current.remove_title_listener(self._show_counts)
            current.remove_window(self._taskbar)
        self._presence = None
        # With or without a presence: the thumbnail icons are this window's.
        taskbar = getattr(self, "_taskbar", None)
        if taskbar is not None:
            taskbar.release()

    def _new_job_from_taskbar(self) -> None:
        from .window_utils import bring_to_front

        bring_to_front(self)
        self.open_submit_dialog()

    def _set_base_title(self, title: str) -> None:
        self._base_title = title
        self.setWindowTitle(self._title_counts + title)

    def _show_counts(self, counts: dict) -> None:
        """Counts first: the task bar and Alt+Tab cut a long title from the end."""
        from .presence import title_prefix

        self._title_counts = title_prefix(counts)
        self.setWindowTitle(self._title_counts + self._base_title)

    def select_job(self, job_id: str) -> None:
        """Select ``job_id``, clearing a filter that hides it."""
        row = self.model.row_of(job_id)
        if row < 0:
            return
        if not self.proxy.mapFromSource(self.model.index(row, 0)).isValid():
            self.txt_filter.clear()
        self._select_job(job_id)
        index = self.proxy.mapFromSource(self.model.index(row, 0))
        if index.isValid():
            self.table.scrollTo(index)

    def nativeEvent(self, event_type, message):  # noqa: N802 - Qt's spelling
        taskbar = getattr(self, "_taskbar", None)
        if taskbar is not None and event_type == b"windows_generic_MSG":
            try:
                if taskbar.handle(message):
                    return True, 0
            except Exception:
                logging.debug("Job Manager: task bar message not handled", exc_info=True)
        # Not super().nativeEvent(): under PySide6 6.11 on Windows, handing its
        # result back crashes Qt with an access violation on the window's very
        # first message. QWidget's own implementation only returns false.
        return False, 0

    def changeEvent(self, event) -> None:  # noqa: N802 - Qt's spelling
        # Looking at the monitor is what "seen" means for a failed job: the
        # tray and the task bar stop showing red once it has been in front.
        if event.type() == QEvent.Type.ActivationChange and self.isActiveWindow():
            current = getattr(self, "_presence", None)
            if current is not None:
                current.acknowledge()
        super().changeEvent(event)

    # --- lifecycle ----------------------------------------------------------

    def _teardown(self) -> None:
        """Let go of the service and deregister. Safe to call twice; polling
        continues in the service, which outlives this dialog."""
        self._log_delivery_closed = True
        if hasattr(self.service, "monitor_open"):
            self.service.monitor_open = False
        try:
            self._remember_view_state()
        except RuntimeError:
            logging.debug("Job Manager: view state not saved", exc_info=True)
        if hasattr(self, "_ticker"):
            self._ticker.stop()
        self._detach_presence()
        self._disconnect_service()
        try:
            from . import forget_window

            forget_window()
        except Exception:
            logging.debug("Job Manager: window deregistration failed", exc_info=True)

    def reject(self) -> None:
        # Esc closes a QDialog through reject(), which never reaches
        # closeEvent, so teardown must happen here too.
        self._teardown()
        super().reject()

    def closeEvent(self, event) -> None:
        # Not modal, so they can outlast this window and would be left orphaned.
        for wizard in list(self._submit_windows):
            wizard.close()
        self._teardown()
        # Accepted, not delegated: QDialog's closeEvent calls reject(), which
        # now tears down as well -- doing both would recurse.
        event.accept()
