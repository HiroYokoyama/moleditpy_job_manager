"""Output file selector dialog.

Allows users to choose which output file from a job to open in MoleditPy.
Downloaded files and verified equal-path mirror files can be opened directly.
Displays all results in a hierarchical folder tree scoped strictly to the job.
"""

from __future__ import annotations

from html import escape

import os
from typing import Callable, List, Optional, Sequence

from PySide6.QtCore import QUrl, Qt
from PySide6.QtGui import QBrush, QColor, QDesktopServices
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from . import PLUGIN_VERSION
from .file_tree import (
    FULL_HEADERS,
    TreeSorter,
    configure_tree,
    folder_factory,
    make_filter_row,
    reveal,
    set_row_size,
)
from .models import Job
from .result_files import (
    LOCAL_CHANGED,
    LOCAL_OTHER,
    LOCAL_OWN,
    downloads_of_others,
    is_result_copy,
    local_copy_state,
)
from .theme import apply_theme, mark_muted
from .tree_utils import (
    IS_REMOTE_ROLE,
    PATH_ROLE,
    ensure_folder_item,
    filter_tree_items,
    split_path,
)

#: A download that is no longer the file this job wrote here: edited, or
#: replaced by something this job list knows nothing about.
CHANGED_TEXT = "Local (changed since download)"

_TYPE_MAP = {
    ".out": "Output File (ORCA / Q-Chem / GAMESS)",
    ".log": "Log File (Gaussian / ORCA)",
    ".fchk": "Formatted Checkpoint File",
    ".chk": "Checkpoint File",
    ".xyz": "XYZ Coordinates",
    ".hess": "Hessian Matrix File",
    ".molden": "Molden Orbital File",
    ".cube": "Gaussian Cube Grid",
    ".dat": "Data File",
    ".json": "JSON Results",
    ".csv": "CSV Spreadsheet",
    ".txt": "Text File",
    ".inp": "Input File",
    ".com": "Gaussian Input File",
}


def describe_file_type(filename: str) -> str:
    """Return a human-readable file category for the given filename."""
    ext = os.path.splitext(filename)[1].lower()
    return _TYPE_MAP.get(ext, f"{ext.upper().lstrip('.')} File" if ext else "File")


def _is_within(path: str, root: str) -> bool:
    """Return whether ``path`` is inside ``root`` on the current OS."""
    from .local_paths import is_within

    return is_within(path, root)


def _relative_name(path: str, root: str) -> str:
    """Return a normalized relative path, or an empty value across drives."""
    try:
        return os.path.relpath(path, root).replace("\\", "/")
    except (OSError, ValueError):
        return ""


def format_file_size(num_bytes: int) -> str:
    """Format bytes into a human-readable string."""
    if num_bytes < 1024:
        return f"{num_bytes} B"
    elif num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    elif num_bytes < 1024 * 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.1f} MB"
    else:
        return f"{num_bytes / (1024 * 1024 * 1024):.2f} GB"


class OutputFileSelectorDialog(QDialog):
    """Dialog allowing the user to select and open any output file from a job."""

    def __init__(
        self,
        service,
        job: Job,
        parent: Optional[QWidget] = None,
        on_open_callback: Optional[Callable[[str], None]] = None,
        on_text_callback: Optional[Callable[[str], None]] = None,
    ) -> None:
        super().__init__(parent)
        self.service = service
        self.job = job
        self.on_open_callback = on_open_callback
        #: Shows a file as plain text. Separate from opening it: any file can
        #: be read this way, whether or not MoleditPy has a loader for it.
        self.on_text_callback = on_text_callback
        self._all_items: List[QTreeWidgetItem] = []
        #: (signal, handler) pairs a download in progress has connected on the
        #: service, which outlives this window. See :meth:`_disconnect_download`.
        self._pending: List[tuple] = []
        #: A single file is on its way into the cache.
        self._caching = False
        #: Which other jobs downloaded to which local path, and which of this
        #: job's files are no longer as it left them. Renewed with every look
        #: at the local files.
        self._claims: dict = {}
        self._changed: set = set()
        self._replaced: set = set()

        self.setWindowTitle(f"Job Manager {PLUGIN_VERSION} - Job Files: {job.name}")
        apply_theme(self)
        self.resize(960, 480)

        self._build_ui()
        self._load_files()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)

        # Headline, filter, tree, buttons -- the same order and the same
        # pieces as the download and tail-file lists.
        self.lbl_headline = QLabel(
            f"Files from <b>{escape(str(self.job.name))}</b>. Double-click a file to view its text."
        )
        self.lbl_headline.setWordWrap(True)
        layout.addWidget(self.lbl_headline)

        filter_row, self.txt_filter = make_filter_row(self._apply_filter)
        layout.addLayout(filter_row)

        self.tree = configure_tree(QTreeWidget(), FULL_HEADERS)
        self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.tree.header().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.tree.header().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.sorter = TreeSorter(self.tree, lambda: self._apply_filter(self.txt_filter.text()))
        self.tree.itemDoubleClicked.connect(lambda item, _: self._open_item(item, as_text=True))
        self.tree.itemSelectionChanged.connect(self._on_selection_changed)
        layout.addWidget(self.tree, 1)

        self.lbl_status = QLabel("")
        self.lbl_status.setTextFormat(Qt.TextFormat.PlainText)
        self.lbl_status.setStyleSheet("font-size: 11px;")
        mark_muted(self.lbl_status)
        layout.addWidget(self.lbl_status)

        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        # A plain action button, not StandardButton.Open: Qt puts the accept
        # role where each platform's convention wants it, which on GNOME,
        # KDE and macOS is the right end, past the other actions. Action
        # buttons keep the order they were added in everywhere.
        self.btn_text = QPushButton("Open in Text Viewer")
        box.addButton(self.btn_text, QDialogButtonBox.ButtonRole.ActionRole)
        self.btn_text.setToolTip("Read the selected non-binary file in the built-in text viewer.")
        self.btn_text.setEnabled(False)
        self.btn_text.clicked.connect(self._open_selected_as_text)
        self.btn_close = box.button(QDialogButtonBox.StandardButton.Close)
        # The box emits rejected for a Close button; connecting clicked as well
        # would reject twice and emit finished twice.
        box.rejected.connect(self.reject)

        self.btn_open = QPushButton("Open in MoleditPy")
        self.btn_open.setDefault(True)
        self.btn_open.clicked.connect(self._open_selected)
        box.addButton(self.btn_open, QDialogButtonBox.ButtonRole.ActionRole)
        from . import get_context

        available = get_context() is not None
        self.btn_open.setVisible(available)
        self.btn_open.setDefault(available)
        self.btn_text.setDefault(not available)

        self.btn_open_folder = QPushButton("Open Containing Folder")
        self.btn_open_folder.setToolTip("Show the downloaded files in the file manager.")
        self.btn_open_folder.clicked.connect(self._open_containing_folder)
        box.addButton(self.btn_open_folder, QDialogButtonBox.ButtonRole.ActionRole)

        self.btn_browse_remote = QPushButton("Browse Host Files...")
        self.btn_browse_remote.setToolTip("List everything in the job's directory on the host.")
        self.btn_browse_remote.clicked.connect(self._fetch_remote_listing)
        box.addButton(self.btn_browse_remote, QDialogButtonBox.ButtonRole.ActionRole)

        layout.addWidget(box)
        buttons = (
            self.btn_open,
            self.btn_text,
            self.btn_close,
            self.btn_open_folder,
            self.btn_browse_remote,
        )
        for button in buttons:
            button.setMinimumWidth(button.sizeHint().width())
        spacing = max(6, box.layout().spacing())
        self.setMinimumWidth(sum(button.minimumWidth() for button in buttons) + spacing * 4 + 24)

    def _load_files(self) -> None:
        """Show what is here at once, then merge in what the host has.

        Downloaded files used to stop the host from being asked at all, so a
        job fetched with a pattern showed only those files and the rest of its
        directory stayed out of sight until Browse Host Files... was pressed.
        """
        local_files = self._get_existing_local_files()
        if local_files:
            self._populate_tree_local(local_files)
        if self.job.remote_dir:
            self._fetch_remote_listing()
        elif not local_files:
            self.lbl_status.setText("No local files or remote directory recorded for this job.")

    def _get_existing_local_files(self) -> List[str]:
        """Find all local (or locally mirrored) output files associated strictly with this job."""
        files: List[str] = []
        seen: set = set()

        def add(path: str) -> None:
            # Normalised before the duplicate check, not after: comparing the
            # raw path and storing the normalised one let a file listed both
            # ways appear twice.
            path = os.path.normpath(path)
            if path not in seen and os.path.isfile(path):
                seen.add(path)
                files.append(path)

        mirror_dir = self._mirrored_job_dir()
        self._claims = downloads_of_others(self.job, self.service.store.jobs.values())
        self._changed = set()
        self._replaced = set()

        def add_result(path: str) -> None:
            # Results land beside the input by default, so running the same
            # file name again replaces them. The older job then showed, and
            # opened, the newer job's output as its own.
            path = os.path.normpath(path)
            if not (mirror_dir and _is_within(path, mirror_dir)) and os.path.isfile(path):
                state = local_copy_state(self.job, path, self._claims)
                if state == LOCAL_OTHER:
                    self._replaced.add(path)
                    return
                if state == LOCAL_CHANGED:
                    self._changed.add(path)
            add(path)

        def add_cached(path: str) -> None:
            # A copy fetched while the job was still writing is not its result.
            try:
                written = os.path.getmtime(path)
            except OSError:
                return
            if written >= self.job.finished_at:
                add(path)

        def add_tree(directory: str, add_file: Callable[[str], None]) -> None:
            # os.walk reports an unreadable directory through onerror, which
            # defaults to skipping it, so there is nothing to catch here.
            for root, _, entries in os.walk(directory):
                for entry in entries:
                    if not entry.startswith("."):
                        add_file(os.path.join(root, entry))

        for path in self.job.downloaded_files or []:
            if path:
                add_result(path)

        if mirror_dir and os.path.isdir(mirror_dir):
            add_tree(mirror_dir, add)

        cache_dir = self._cache_dir()
        if os.path.isdir(cache_dir):
            add_tree(cache_dir, add_cached)

        # A job directory of its own under the download root holds only this
        # job's files, so all of them are listed. A shared working directory
        # (results beside the input) holds other things too, so there only the
        # downloaded files above count.
        local_dir = self.job.local_dir
        if local_dir and os.path.isdir(local_dir):
            if _is_within(local_dir, self.service.store.download_root()):
                add_tree(local_dir, add_result)

        return files

    def _replaced_note(self) -> str:
        """Why a file that was downloaded is offered from the host again."""
        if not self._replaced:
            return ""
        return f" {len(self._replaced)} local file(s) now belong to another job."

    def _relative_local_path(self, path: str, mirror_dir: str, cache_dir: str) -> str:
        """Return a relative path suited for displaying in the tree hierarchy."""
        if mirror_dir and _is_within(path, mirror_dir):
            rel = _relative_name(path, mirror_dir)
            if rel:
                return rel
        if self.job.local_dir and _is_within(path, self.job.local_dir):
            rel = _relative_name(path, self.job.local_dir)
            if rel:
                return rel
        if cache_dir and _is_within(path, cache_dir):
            rel = _relative_name(path, cache_dir)
            if rel:
                return rel
        return os.path.basename(path)

    def _populate_tree_local(self, paths: Sequence[str]) -> None:
        """Fill tree with local and mirrored files structured as a folder hierarchy."""
        opened = self._open_folder_keys()
        self.tree.clear()
        self._all_items.clear()

        from .runner import primary_output

        selected_item: Optional[QTreeWidgetItem] = None
        mirror_dir = self._mirrored_job_dir()
        norm_mirror = os.path.normpath(mirror_dir) if mirror_dir else ""
        cache_dir = self._cache_dir()
        folders: dict = {}
        relative = {path: self._relative_local_path(path, norm_mirror, cache_dir) for path in paths}
        # Never the wrapper's own job.log: it is this plugin's file, and
        # opening it is not what "open the result" means. Ranked by the names
        # shown, so a mirror and the cache count depth from the same place.
        primary_rel = primary_output(list(relative.values()), self.job.log_file)
        primary_path = next(
            (
                p
                for p in sorted(paths, key=self._changed.__contains__)
                if relative[p] == primary_rel
            ),
            "",
        )

        for path in paths:
            rel_name = relative[path]
            parts = split_path(rel_name)
            if not parts:
                continue

            parent = ensure_folder_item(
                self.tree,
                folders,
                parts[:-1],
                folder_factory(columns=len(FULL_HEADERS)),
                expand=False,
            )
            filename = parts[-1]

            size = self._bytes_of(path)
            size_str = "-" if size is None else format_file_size(size)
            type_str = describe_file_type(filename)
            if norm_mirror and _is_within(path, norm_mirror):
                location = "Mirror (no download needed)"
                tooltip = f"Opened directly from the host's local mirror:\n{path}"
            else:
                location = CHANGED_TEXT if path in self._changed else "Local"
                tooltip = path

            item = QTreeWidgetItem([filename, size_str, type_str, location])
            set_row_size(item, size)
            item.setData(0, PATH_ROLE, path)
            item.setData(0, IS_REMOTE_ROLE, False)
            item.setToolTip(0, tooltip)

            if parent is None:
                self.tree.addTopLevelItem(item)
            else:
                parent.addChild(item)
            self._all_items.append(item)

            if path == primary_path:
                selected_item = item

        self._reopen_folders(folders, opened)
        self.sorter.sort()
        if selected_item is not None:
            self._select(selected_item)
        elif self._all_items:
            self._select(self._all_items[0])
        # This window's own pick, not the user's: the host's listing may
        # choose a better primary output when it arrives.
        self._auto_key = self._item_key(self.tree.currentItem())

        self.lbl_status.setText(f"{len(paths)} file(s) available locally.")
        self.btn_open_folder.setEnabled(True)
        self._apply_filter(self.txt_filter.text())

    def _fetch_remote_listing(self) -> None:
        """Query host for file list in the remote directory."""
        if not self.job.remote_dir:
            self.lbl_status.setText("No remote directory recorded for this job.")
            return

        self.lbl_status.setText("Listing files on host...")
        self.btn_browse_remote.setEnabled(False)

        def on_ok(names: list) -> None:
            self.btn_browse_remote.setEnabled(True)
            self._populate_tree_remote(names)

        def on_error(msg: str) -> None:
            self.btn_browse_remote.setEnabled(True)
            # The local rows stay: an offline host must not empty the window.
            shown = sum(1 for item in self._all_items if not item.data(0, IS_REMOTE_ROLE))
            prefix = f"{shown} file(s) available locally. " if shown else ""
            self.lbl_status.setText(
                f"{prefix}Could not list remote files: {msg}{self._replaced_note()}"
            )

        self.service.list_remote_results(self.job, on_ok, on_error, owner=self)

    def _cache_dir(self) -> str:
        """Where fetch_file_to_cache put this job's files. Creates nothing."""
        from .store import CACHE_DIRNAME, work_path

        store = getattr(self.service, "store", None)
        directory = getattr(store, "directory", "") if store is not None else ""
        return work_path(CACHE_DIRNAME, self.job.id, directory)

    def _mirrored_job_dir(self) -> str:
        """Return the verified equal-path directory for this job, if any."""
        from .models import HostProfile

        host = self.service.store.hosts.get(self.job.host_id)
        if not isinstance(host, HostProfile):
            return ""
        try:
            return host.mirrored_job_dir(self.job.remote_dir)
        except (OSError, TypeError, ValueError):
            return ""

    def _populate_tree_remote(self, names: Sequence[str]) -> None:
        """Populate the tree with remote files under the host's folder structure,
        merging in any already-downloaded local files."""
        # The listing arrives after the local rows were drawn; whatever the
        # user picked meanwhile stays picked.
        kept = self._item_key(self.tree.currentItem())
        if kept == getattr(self, "_auto_key", ""):
            kept = ""
        opened = self._open_folder_keys()
        self.tree.clear()
        self._all_items.clear()

        local_files = self._get_existing_local_files()
        local_map = {}
        #: Left out while the host still has the job's own version of the file.
        changed = {}
        mirror_dir = self._mirrored_job_dir()
        cache_dir = self._cache_dir()
        for path in local_files:
            relative = self._relative_local_path(path, mirror_dir, cache_dir)
            if relative:
                (changed if path in self._changed else local_map)[relative] = path

        from .runner import primary_output

        primary_name = primary_output(list(names), self.job.log_file).replace("\\", "/")
        selected_item: Optional[QTreeWidgetItem] = None
        kept_item: Optional[QTreeWidgetItem] = None
        folders: dict = {}
        listed: set = set()

        def place(item: QTreeWidgetItem, parts: Sequence[str]) -> None:
            parent = ensure_folder_item(
                self.tree,
                folders,
                parts[:-1],
                folder_factory(columns=len(FULL_HEADERS)),
                expand=False,
            )
            if parent is None:
                self.tree.addTopLevelItem(item)
            else:
                parent.addChild(item)
            self._all_items.append(item)

        for name in names:
            if not name or name.startswith("."):
                continue
            parts = split_path(name)
            if not parts:
                continue
            local_key = "/".join(parts)
            listed.add(local_key)
            if local_key not in local_map:
                here = self._already_here(parts)
                if here:
                    local_map[local_key] = here
            item = self._remote_file_row(name, parts, local_map, mirror_dir)
            place(item, parts)
            if local_key == primary_name:
                selected_item = item
            if kept and local_key == kept:
                kept_item = item

        # Downloaded files the host no longer lists (its directory cleaned up,
        # or a file renamed there) are still here and still openable.
        for relative, path in changed.items():
            if relative not in listed:
                local_map.setdefault(relative, path)
        used = {path for item in self._all_items for path in [item.data(0, PATH_ROLE)]}
        local_only = 0
        for relative, path in sorted(local_map.items()):
            parts = split_path(relative)
            if not parts or "/".join(parts) in listed or path in used:
                continue
            local_only += 1
            location = CHANGED_TEXT if path in self._changed else "Local"
            item = QTreeWidgetItem(
                [parts[-1], self._size_of(path), describe_file_type(parts[-1]), location]
            )
            set_row_size(item, self._bytes_of(path))
            item.setData(0, PATH_ROLE, path)
            item.setData(0, IS_REMOTE_ROLE, False)
            item.setToolTip(0, path)
            place(item, parts)
            if kept and "/".join(parts) == kept:
                kept_item = item

        self._reopen_folders(folders, opened)
        self.sorter.sort()
        current = kept_item or selected_item or (self._all_items[0] if self._all_items else None)
        if current is not None:
            self._select(current)

        here = sum(1 for item in self._all_items if not item.data(0, IS_REMOTE_ROLE))
        status = f"{len(listed)} file(s) on host, {here} available here"
        if local_only:
            status += f" ({local_only} no longer on the host)"
        self.lbl_status.setText(f"{status}.{self._replaced_note()}")
        self._apply_filter(self.txt_filter.text())

    def _already_here(self, parts: Sequence[str]) -> str:
        """A local copy of a host file that was never recorded as downloaded.

        The job's own input is uploaded, not downloaded, so it was listed as
        "not downloaded" although it sits right beside the results; and a file
        already in the results folder (fetched by hand, or skipped because it
        was the input) was offered for download again. A file in the results
        folder counts only if it was written after the job was submitted, so
        an earlier run's output of the same name is not taken for this one's,
        and only if no other job downloaded it: nor is a later run's.
        """
        if len(parts) == 1:
            for path in self.job.input_files or []:
                if path and os.path.basename(path) == parts[0] and os.path.isfile(path):
                    # The job may have written its own version of the input.
                    for result in self.job.downloaded_files or []:
                        if is_result_copy(result, path) and os.path.isfile(result):
                            return os.path.normpath(result)
                    return os.path.normpath(path)
        inputs = [p for p in self.job.input_files or [] if p]
        folder = self.job.local_dir or (os.path.dirname(inputs[0]) if inputs else "")
        if not folder:
            return ""
        candidate = os.path.normpath(os.path.join(folder, *parts))
        try:
            written = os.path.getmtime(candidate)
        except OSError:
            return ""
        if not os.path.isfile(candidate):
            return ""
        # Two minutes of slack for a host whose clock runs a little behind.
        if self.job.submitted_at and written < self.job.submitted_at - 120:
            return ""
        if local_copy_state(self.job, candidate, getattr(self, "_claims", {})) != LOCAL_OWN:
            return ""
        return candidate

    def _place_is_taken(self, remote_name: str) -> bool:
        """Whether downloading this file would write over one that is not this
        job's any more: a later job's result, or something the user changed."""
        inputs = [p for p in self.job.input_files or [] if p]
        folder = self.job.local_dir or (os.path.dirname(inputs[0]) if inputs else "")
        path = os.path.join(folder, *split_path(remote_name)) if folder else ""
        return bool(
            path
            and os.path.isfile(path)
            and local_copy_state(self.job, path, self._claims) != LOCAL_OWN
        )

    @staticmethod
    def _size_of(path: str) -> str:
        try:
            return format_file_size(os.path.getsize(path))
        except OSError:
            return "-"

    @staticmethod
    def _bytes_of(path: str) -> Optional[int]:
        try:
            return os.path.getsize(path)
        except OSError:
            return None

    def _open_folder_keys(self) -> set:
        """The folders the user has open, to keep open when the tree is rebuilt."""
        keys = set()
        stack = [self.tree.topLevelItem(i) for i in range(self.tree.topLevelItemCount())]
        while stack:
            item = stack.pop()
            if item.childCount():
                if item.isExpanded():
                    keys.add(self._item_key(item))
                stack.extend(item.child(i) for i in range(item.childCount()))
        return keys

    @staticmethod
    def _reopen_folders(folders: dict, keys: set) -> None:
        for parts, folder in folders.items():
            if "/".join(parts) in keys:
                folder.setExpanded(True)

    def _select(self, item: QTreeWidgetItem) -> None:
        """Select a row, opening the folders it is in: they start closed."""
        reveal(item)
        self.tree.setCurrentItem(item)

    @staticmethod
    def _item_key(item: Optional[QTreeWidgetItem]) -> str:
        """A row's place in the tree, the same whether it was drawn as a local
        file or as a host file."""
        parts = []
        while item is not None:
            parts.append(item.text(0))
            item = item.parent()
        return "/".join(reversed(parts))

    @staticmethod
    def _remote_file_row(
        name: str, parts: Sequence[str], local_map: dict, mirror_dir: str
    ) -> QTreeWidgetItem:
        """The row of a file the host listed, wherever the file can be opened from."""
        filename = parts[-1]
        mirrored_path = os.path.join(mirror_dir, *parts) if mirror_dir else ""
        local_path = local_map.get("/".join(parts))
        if local_path is None and len(parts) == 1:
            local_path = local_map.get(filename)
        size: Optional[int] = None
        if local_path is not None:
            try:
                size = os.path.getsize(local_path)
                size_str = format_file_size(size)
            except OSError:
                size_str = "-"
            location = "Local"
            is_remote = False
            target_data = local_path
            tooltip = target_data
        elif mirrored_path and os.path.isfile(mirrored_path):
            try:
                size = os.path.getsize(mirrored_path)
                size_str = format_file_size(size)
            except OSError:
                size_str = "-"
            location = "Mirror (no download needed)"
            is_remote = False
            target_data = mirrored_path
            tooltip = f"Opened directly from the host's local mirror:\n{mirrored_path}"
        else:
            size_str = "-"
            location = "On Host (Not Downloaded)"
            is_remote = True
            target_data = name
            tooltip = f"Remote file: {name} (download the job, or open it, to fetch it)"

        item = QTreeWidgetItem([filename, size_str, describe_file_type(filename), location])
        set_row_size(item, size)
        item.setData(0, PATH_ROLE, target_data)
        item.setData(0, IS_REMOTE_ROLE, is_remote)
        item.setToolTip(0, tooltip)
        if is_remote:
            # Greyed rather than hidden: seeing what exists but is not
            # here yet is the point of listing the host at all.
            gray = QColor("#8b949e")
            for column in range(4):
                item.setForeground(column, gray)
            italic = item.font(0)
            italic.setItalic(True)
            item.setFont(0, italic)
        return item

    def _apply_filter(self, text: str) -> None:
        """Filter tree rows based on search input while preserving folder hierarchy."""
        filter_tree_items(self.tree, text)

    def _open_selected(self) -> None:
        item = self.tree.currentItem()
        if item is not None and not item.isHidden():
            self._open_item(item)

    def _open_selected_as_text(self) -> None:
        item = self.tree.currentItem()
        if item is not None and not item.isHidden():
            self._open_item(item, as_text=True)

    def _open_item(self, item: QTreeWidgetItem, as_text: bool = False) -> None:
        """Open the clicked/selected item -- a folder header does nothing."""
        is_remote = item.data(0, IS_REMOTE_ROLE)
        if is_remote is None:
            # A folder row: not a file at all, nothing to open.
            return
        data = item.data(0, PATH_ROLE)

        if not is_remote:
            local_path = data
            if os.path.isfile(local_path):
                if self._dispatch_open(local_path, as_text=as_text) and not as_text:
                    self.accept()
            else:
                QMessageBox.warning(self, "Open File", f"File not found on disk:\n{local_path}")
            return

        # Remote and not mirrored: opening it needs a download first, which
        # used to happen silently -- clicking Open did nothing at all, and
        # nothing on screen said why.
        answer = QMessageBox.question(
            self,
            "Not downloaded yet",
            f"'{data}' has not been downloaded.\n\nDownload it now and open it?",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._download_and_open(item, data, as_text=as_text)

    def _disconnect_download(self) -> None:
        """Drop the handlers a pending download left connected. Safe to repeat.

        The service outlives this window by design, so a handler still attached
        when the dialog closes is a closure holding a deleted widget: the next
        download of this job called setEnabled on it and took the application
        down with it. Nothing disconnected them on any path where neither
        signal arrived -- a refused download, or the window simply being shut.
        """
        for signal, handler in self._pending or []:
            try:
                signal.disconnect(handler)
            except TypeError:
                # Already disconnected by whichever handler ran first.
                pass
        self._pending = []

    def _download_and_open(
        self, item: QTreeWidgetItem, remote_name: str, as_text: bool = False
    ) -> None:
        # One at a time: a double-click reaches this while the button that
        # would have blocked it is disabled, and the second call's handlers
        # then waited on a download the service had already refused.
        if self._pending or self._caching:
            return
        self.btn_open.setEnabled(False)
        self.lbl_status.setText(f"Downloading {remote_name}...")
        job_id = self.job.id
        if self._place_is_taken(remote_name):
            self._cache_and_open(remote_name, as_text)
            return

        def on_ready(finished_id, paths) -> None:
            if finished_id != job_id:
                return
            self._disconnect_download()
            self.btn_open.setEnabled(True)
            wanted = remote_name.replace("\\", "/").strip("/")
            local_root = self.job.local_dir or ""
            match = next(
                (
                    p
                    for p in paths or []
                    if (
                        (
                            _relative_name(p, local_root) == wanted
                            if local_root
                            else os.path.basename(p) == wanted
                        )
                        or ("/" not in wanted and os.path.basename(p) == wanted)
                    )
                ),
                None,
            )
            if match is None:
                self.lbl_status.setText(f"Download finished, but {remote_name} was not in it.")
                return
            self._show_downloaded(remote_name, match, as_text)

        def on_error(finished_id: str, msg: str) -> None:
            if finished_id != job_id:
                return
            self._disconnect_download()
            self.btn_open.setEnabled(True)
            self.lbl_status.setText(f"Could not download {remote_name}: {msg}")

        self.service.results_ready.connect(on_ready)
        self.service.download_failed.connect(on_error)
        self._pending = [
            (self.service.results_ready, on_ready),
            (self.service.download_failed, on_error),
        ]
        if not self.service.download(self.job, names=[remote_name]):
            # Refused, so neither handler will ever fire: an auto-download for
            # this job was already running. Put the window back rather than
            # leaving it reading "Downloading..." for good.
            self._disconnect_download()
            self.btn_open.setEnabled(True)
            self.lbl_status.setText(
                f"{self.job.name} is already downloading; try again when it has finished."
            )

    def _cache_and_open(self, remote_name: str, as_text: bool) -> None:
        """Fetch one file into this job's cache, leaving the results folder alone."""
        self._caching = True

        def on_ok(path: str) -> None:
            self._caching = False
            self.btn_open.setEnabled(True)
            self._show_downloaded(remote_name, str(path), as_text)

        def on_error(msg: str) -> None:
            self._caching = False
            self.btn_open.setEnabled(True)
            self.lbl_status.setText(f"Could not download {remote_name}: {msg}")

        self.service.fetch_file_to_cache(self.job, remote_name, on_ok, on_error, owner=self)

    def _show_downloaded(self, remote_name: str, match: str, as_text: bool) -> None:
        """Turn the host file's row into a local one, and open the file."""
        # A refresh may have deleted the originally clicked tree item.
        # Update only rows belonging to the current tree.
        for row in self._all_items:
            if row.data(0, IS_REMOTE_ROLE) and row.data(0, PATH_ROLE) == remote_name:
                row.setData(0, PATH_ROLE, match)
                row.setData(0, IS_REMOTE_ROLE, False)
                row.setText(3, "Local")
                row.setToolTip(0, match)
                size = self._bytes_of(match)
                set_row_size(row, size)
                row.setText(1, "-" if size is None else format_file_size(size))
                for column in range(4):
                    row.setForeground(column, QBrush())
                font = row.font(0)
                font.setItalic(False)
                row.setFont(0, font)
        self.lbl_status.setText(f"Downloaded {remote_name}.")
        self._apply_filter(self.txt_filter.text())
        if self._dispatch_open(match, as_text=as_text) and not as_text:
            self.accept()

    def _on_selection_changed(self) -> None:
        item = self.tree.currentItem()
        is_file = item is not None and item.data(0, IS_REMOTE_ROLE) is not None
        self.btn_open.setEnabled(is_file)
        self.btn_text.setEnabled(is_file)

    def _dispatch_open(self, path: str, as_text: bool = False) -> bool:
        """Hand the file path to the host opener callback or default open_in_host."""
        if as_text:
            from .result_view import is_binary_file

            try:
                binary = is_binary_file(path)
            except OSError as exc:
                self.lbl_status.setText(f"Could not read file: {exc}")
                return False
            if binary:
                self.lbl_status.setText(
                    "This file appears to be binary."
                    + (" Use Open in MoleditPy to open it." if not self.btn_open.isHidden() else "")
                )
                return False
            if self.on_text_callback is not None:
                self.on_text_callback(path)
                return True
            from .jobs_dialog import show_text_window

            # Keep the viewer independent of the browser's lifetime.
            show_text_window(
                path,
                self.parentWidget(),
                on_opened=lambda: self.accept() if self.isVisible() else None,
            )
            return True
        if self.on_open_callback is not None:
            return self.on_open_callback(path) is not False

        from .jobs_dialog import open_in_host

        return bool(open_in_host(path))

    def _open_containing_folder(self) -> None:
        """Open the folder in system file manager."""
        target_dir = ""
        mirror_dir = self._mirrored_job_dir()
        if mirror_dir and os.path.isdir(mirror_dir):
            target_dir = mirror_dir
        elif self.job.local_dir and os.path.isdir(self.job.local_dir):
            target_dir = self.job.local_dir
        else:
            cache_dir = self._cache_dir()
            if os.path.isdir(cache_dir):
                target_dir = cache_dir

        if target_dir and os.path.isdir(target_dir):
            QDesktopServices.openUrl(QUrl.fromLocalFile(target_dir))
        else:
            QMessageBox.information(
                self,
                "Open Folder",
                "No local directory has been created for this job yet.\n"
                "Open a file or download results first.",
            )

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt's spelling
        self._disconnect_download()
        super().closeEvent(event)

    def reject(self) -> None:
        # Esc and the Close button both come through here with no closeEvent.
        self._disconnect_download()
        super().reject()

    def accept(self) -> None:
        self._disconnect_download()
        super().accept()


__all__ = ["OutputFileSelectorDialog", "describe_file_type", "format_file_size"]
