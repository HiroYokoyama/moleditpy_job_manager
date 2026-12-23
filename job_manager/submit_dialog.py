"""New Job dialog: pick a host, an input file and a submit preset."""

from __future__ import annotations

import copy

import os
from typing import ClassVar, List, Optional, Sequence

from PySide6.QtCore import Qt
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from . import PLUGIN_VERSION, input_scan, structure_relay
from .command_templates import CommandTemplate
from .credentials import ensure_password
from .input_files_panel import InputFilesPanel
from .input_names import primary_first
from .input_names import check_input_name, check_upload_names
from .models import (
    NOTE_MAX,
    SCHEDULER_SHELL,
    SCHEDULER_SLURM,
    SCHEDULER_WINDOWS,
    HostProfile,
    Job,
    SubmitPreset,
    sanitize_name,
)
from .runner import make_remote_dir
from .schedulers import (
    format_command,
    get_scheduler,
    numbered_file_tags,
    references_input,
    retired_tags_message,
    requested_cores,
    requested_memory_mb,
    submit_arguments,
)
from .service import JobService
from .submission_config import (
    _DELETE_TEMPLATE as _DELETE_TEMPLATE,
)
from .submission_config import (
    _MANAGE_TEMPLATES as _MANAGE_TEMPLATES,
)
from .submission_config import (
    _SAVE_TEMPLATE as _SAVE_TEMPLATE,
)
from .submission_config import (
    _SET_DEFAULT as _SET_DEFAULT,
)
from .submission_config import (
    BATCH_TEXT as BATCH_TEXT,
)
from .submission_config import (
    BESIDE_INPUT_TEXT as BESIDE_INPUT_TEXT,
)
from .submission_config import (
    CHAIN_ANY_TEXT as CHAIN_ANY_TEXT,
)
from .submission_config import (
    CHAIN_TEXT as CHAIN_TEXT,
)
from .submission_config import (
    DOWNLOAD_ALL_TEXT as DOWNLOAD_ALL_TEXT,
)
from .submission_config import (
    FORCE_TEXT as FORCE_TEXT,
)
from .submission_config import (
    INPUT_FILTER as INPUT_FILTER,
)
from .submission_config import (
    INPUT_FILTERS as INPUT_FILTERS,
)
from .submission_config import (
    NOTHING_TO_FOLLOW as NOTHING_TO_FOLLOW,
)
from .submission_config import (
    RELAY_HINT as RELAY_HINT,
)
from .submission_config import (
    RELAY_TITLE as RELAY_TITLE,
)
from .submission_config import (
    REMOTE_HINT as REMOTE_HINT,
)
from .submission_config import (
    with_reason as with_reason,
)
from .submission_resources import SubmissionResources
from .submission_templates import SubmissionTemplates
from .theme import apply_theme, mark_muted
from .window_utils import accept_drop_as_copy, make_independent, set_spin_value
from .wheel_guard import install_wheel_guard


#: Example Modules / Pre-commands / Extra directives per scheduler, so that
#: the hint is in the language the job script is actually written in.
_MODULES_EXAMPLE = "orca/5.0.4\nopenmpi/4.1.1"

_SHELL_PLACEHOLDERS = {
    "slurm": (
        _MODULES_EXAMPLE,
        "export OMP_NUM_THREADS=$SLURM_CPUS_PER_TASK",
        "#SBATCH --exclusive",
    ),
    "pbs": (_MODULES_EXAMPLE, "export OMP_NUM_THREADS=$NCPUS", "#PBS -l place=excl"),
    "sge": (_MODULES_EXAMPLE, "export OMP_NUM_THREADS=$NSLOTS", "#$ -l h_vmem=4G"),
    "shell": (_MODULES_EXAMPLE, "export OMP_NUM_THREADS=8", ""),
    "windows": ("", "$env:OMP_NUM_THREADS = 8", ""),
}


class SubmitDialog(QDialog):
    """Collects everything needed for one submission and previews the script."""

    def __init__(self, service: JobService, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.service = service
        self.store = service.store
        self.setWindowTitle(f"Job Manager {PLUGIN_VERSION} - Submit Job")
        make_independent(self)
        apply_theme(self)
        self.resize(760, self._preferred_height(640))
        self.setAcceptDrops(True)
        #: Set once the user picks a host themselves, so a later file-mirror
        #: detection does not override a deliberate choice.
        self._host_chosen_by_user = False
        #: What the resource scan last wrote into Memory and CPUs. A field
        #: still holding it was filled by the scan rather than decided, so the
        #: next file's scan may replace it -- with the box ticked the fields are
        #: read-only, and a first file's numbers otherwise outlived the file.
        self._scanned_memory = ""
        self._scanned_cpus = 0
        #: What the last preset put into Memory and CPUs. A starred or
        #: last-used preset fills them before a dropped input is read, and
        #: treating its numbers as typed-in kept the input's own request out
        #: while the box was ticked and both fields were read-only. They are
        #: also what a file stating nothing falls back to.
        self._preset_memory = ""
        self._preset_cpus = 1
        self._preset_ntasks = 1
        #: Tasks was changed in the form. Until then it holds the preset's
        #: number or one the scan wrote, and the scan may write it again.
        self._ntasks_by_hand = False
        self._writing_ntasks = False
        self._server_check_pending = False
        #: Set by a prefill that brings its own preset (Resubmit): the preset
        #: Settings would open on must not be put over it.
        self._explicit_preset = False
        #: The helper-queue host the chain box was last reset for: it opens
        #: unticked there, and a later refresh must not untick the user's choice.
        self._chain_reset_for = ""
        self._build_ui()
        self.templates = SubmissionTemplates(
            self.store,
            self.selected_files,
            self.txt_command,
            self.txt_globs,
            self.cmb_template,
            self,
            current_host=self.current_host,
        )
        self._reload_templates()
        self._reload_hosts()
        # So the relay box already shows its greyed-out reason on open, before
        # any file has been added.
        self._update_relay_row()
        # A job submitted or ended elsewhere changes what this one would follow.
        self.service.jobs_changed.connect(self._on_jobs_changed)
        self.finished.connect(self._disconnect_updates)
        self._updates_connected = True

    def _disconnect_updates(self, *_args) -> None:
        if not self._updates_connected:
            return
        self._updates_connected = False
        self.service.jobs_changed.disconnect(self._on_jobs_changed)

    def _on_jobs_changed(self) -> None:
        self._update_chain_row()
        self._refresh_preview()

    # --- prefilling ---------------------------------------------------------

    def prefill(
        self,
        files: Optional[List[str]] = None,
        name: str = "",
        host_id: str = "",
        preset: Optional[dict] = None,
        remote_dir: str = "",
        remote_input: str = "",
        batch: bool = False,
        handoff: bool = False,
    ) -> None:
        """Populate the form from outside: an input-generator handoff or Resubmit.

        ``handoff`` marks the call as another plugin's ``submit_file``, which
        prefers a host with a local mirror over whichever was used last (see
        :meth:`Store.preferred_mirrored_host`).
        """
        if preset:
            self._explicit_preset = True
        if remote_dir:
            self.box_remote.setChecked(True)
            self.txt_remote_dir.setText(remote_dir)
            self.txt_remote_input.setText(remote_input)
        if not host_id and files:
            # A file already inside a host's local mirror is already on that
            # host, so open on it rather than whichever was used last -- unless
            # the one used last mirrors it too, which is the machine meant.
            owner = self.store.host_for_local_path(
                files[0], prefer_id=self.store.get_pref("last_host_id", "") or ""
            )
            if owner is not None:
                host_id = owner.id
        guessed = False
        if not host_id and handoff:
            preferred = self.store.preferred_mirrored_host(
                self.store.get_pref("last_host_id", "") or ""
            )
            if preferred is not None:
                host_id = preferred.id
                guessed = True
        if host_id:
            index = self.cmb_host.findData(host_id)
            if index >= 0:
                self.cmb_host.setCurrentIndex(index)
                # A named host is deliberate and must not move later; a guessed
                # one is not -- real mirror evidence added afterwards can still
                # override it.
                self._host_chosen_by_user = not guessed
        if preset:
            # The job's own settings, not a saved preset: showing a preset's
            # name over them would let Save write them into that preset.
            self.cmb_preset.blockSignals(True)
            self.cmb_preset.setCurrentIndex(0)
            self.cmb_preset.blockSignals(False)
            self._sync_default_star()
            self._apply_preset(SubmitPreset.from_dict(preset))
        if files:
            self.file_table.setRowCount(0)
            for path in files:
                if path:
                    self.file_table.add_path(path)
            first = os.path.dirname(files[0])
            if first:
                self.store.set_pref("last_input_dir", first)
            # After any preset above, so a resubmit keeps the numbers it ran
            # with: the scan only fills a field still at its default.
            if not preset:
                self._apply_scanned_resources(files[0])
        self._update_batch_row()
        self._update_relay_row()
        if batch:
            self.chk_batch.setChecked(True)
        if name:
            self.txt_job_name.setText(name)
        elif files:
            self.txt_job_name.setText(os.path.splitext(os.path.basename(files[0]))[0])
        elif remote_input:
            self.txt_job_name.setText(os.path.splitext(os.path.basename(remote_input))[0])
        self._reload_templates()
        if files and not preset:
            default_cmds = {"orca {input} > {stem}.out", "$(which orca) {input} > {stem}.out"}
            current_cmd = self.txt_command.text().strip()
            if not current_cmd or current_cmd in default_cmds:
                self._apply_suggested_template(force=True)
            else:
                self._apply_suggested_template(force=False)
        self._refresh_preview()

    # --- construction -------------------------------------------------------

    @staticmethod
    def _preferred_height(wanted: int) -> int:
        """``wanted``, or as much of the screen as there is (the body scrolls)."""
        screen = QApplication.primaryScreen()
        if screen is None:
            return wanted
        return max(400, min(wanted, int(screen.availableGeometry().height() * 0.9)))

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        # Everything except the buttons scrolls, so Submit stays reachable.
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        body = QWidget()
        scroll.setWidget(body)
        install_wheel_guard(body)
        outer.addWidget(scroll, 1)
        layout = QVBoxLayout(body)
        layout.setContentsMargins(0, 0, 0, 0)

        top = QFormLayout()
        self.cmb_host = QComboBox()
        self.cmb_host.currentIndexChanged.connect(self._on_host_changed)
        # activated, not currentIndexChanged: fires only for a user choice, not
        # for filling the list or an automatic detection.
        self.cmb_host.activated.connect(self._on_host_picked_by_user)
        self.cmb_preset = QComboBox()
        self.cmb_preset.currentIndexChanged.connect(self._on_preset_changed)
        # Beside the list they act on, and well away from Submit.
        self.btn_save_preset = QPushButton("Save")
        self.btn_save_preset.setToolTip(
            "Save these settings: over the selected preset, or ask for a name "
            "to save a new one when (new preset) is selected."
        )
        self.btn_save_preset.clicked.connect(self._save_preset)
        self.btn_delete_preset = QPushButton("Delete")
        self.btn_delete_preset.setToolTip("Delete the selected preset.")
        self.btn_delete_preset.clicked.connect(self._delete_preset)
        self.btn_delete_preset.setEnabled(False)
        self.btn_default_preset = QPushButton()
        self.btn_default_preset.setCheckable(True)
        self.btn_default_preset.setEnabled(False)
        # The glyph carries the state: a highlighted button alone did not read as on/off.
        self.btn_default_preset.toggled.connect(self._label_default_star)
        self._label_default_star(False)
        self.btn_default_preset.clicked.connect(self._toggle_default_preset)
        preset_row = QWidget()
        preset_layout = QHBoxLayout(preset_row)
        preset_layout.setContentsMargins(0, 0, 0, 0)
        preset_layout.addWidget(self.cmb_preset, 1)
        preset_layout.addWidget(self.btn_default_preset)
        preset_layout.addWidget(self.btn_save_preset)
        preset_layout.addWidget(self.btn_delete_preset)
        self.txt_job_name = QLineEdit()
        self.txt_note = QLineEdit()
        self.txt_note.setMaxLength(NOTE_MAX)
        self.txt_note.setPlaceholderText("Optional free text kept with the job")
        self.txt_note.setToolTip(
            "Kept with the job: shown in the job list and its details. A Job Server also shows it in its "
            "lists and shared queue, to everyone signed in there."
        )
        top.addRow("Host", self.cmb_host)
        top.addRow("Preset", preset_row)
        top.addRow("Job name", self.txt_job_name)
        top.addRow("Note", self.txt_note)
        layout.addLayout(top)

        # Short title: a group box is at least as wide as its title, and a long
        # one here forced a horizontal scrollbar on the whole form.
        self.file_panel = InputFilesPanel(self)
        files_box = self.file_panel
        files_layout = self.file_panel.files_layout
        self.file_panel.browse_requested.connect(self._add_files)
        self.file_panel.paths_added.connect(self.add_files)
        self.file_panel.files_changed.connect(self._files_reordered)
        self.file_table = self.file_panel.file_table
        self.txt_selected_path = self.file_panel.txt_selected_path
        self.btn_remove_file = self.file_panel.btn_remove_file
        self.btn_file_up = self.file_panel.btn_file_up
        self.btn_file_down = self.file_panel.btn_file_down
        self.txt_add_paths = self.file_panel.txt_add_paths
        self.lbl_file_message = self.file_panel.lbl_file_message
        self.chk_batch = QCheckBox(BATCH_TEXT)
        self.chk_batch.setToolTip(
            "One independent job per file, each running the command below on "
            "its own -- rather than one job with every file uploaded to it.\n\n"
            "Shown only with more than one file, and not together with 'Work "
            "already on the host', which names a single file for {input}.\n\n"
            "Dropping several files onto the monitor opens one window per file "
            "instead, so each can have its own command; hold Shift while dropping "
            "to keep them as one job. Files dropped onto this window join this job."
        )
        self.chk_batch.toggled.connect(self._on_batch_toggled)
        self.chk_batch.setVisible(False)
        files_layout.addWidget(self.chk_batch)
        layout.addWidget(files_box)
        layout.addWidget(self._build_remote_box())
        layout.addWidget(self._build_structure_relay_box())

        tabs = QTabWidget()
        tabs.addTab(self._build_resources_tab(), "Resources")
        tabs.addTab(self._build_preview_tab(), "Script preview")
        layout.addWidget(tabs, 1)
        # Built with the resources tab, but shown up here: the command is what
        # the job *is*, not just a detail behind a tab of queue settings.
        top.addRow("Command", self.command_row)

        box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self.btn_submit = box.button(QDialogButtonBox.StandardButton.Ok)
        self.btn_submit.setText("Submit")
        box.accepted.connect(self._submit)
        box.rejected.connect(self.reject)
        # Outside the scroll area, so it stays put however far the body scrolls.
        self.lbl_submit_error = QLabel("")
        self.lbl_submit_error.setTextFormat(Qt.TextFormat.PlainText)
        self.lbl_submit_error.setWordWrap(True)
        self.lbl_submit_error.hide()
        outer.addWidget(self.lbl_submit_error)
        outer.addWidget(box)

    def _build_remote_box(self) -> QWidget:
        """Point the job at work already staged on the host, uploading nothing."""
        box = QGroupBox("Work already on the host")
        box.setCheckable(True)
        box.setChecked(False)
        box.setToolTip(
            "Run the job in a directory that is already on the host, instead of a new one."
        )
        self.box_remote = box
        form = QFormLayout(box)

        self.txt_remote_dir = QLineEdit()
        self.txt_remote_dir.setPlaceholderText("~/runs/mol42")
        self.txt_remote_dir.setToolTip(
            "Absolute, or relative to your home on the host. It has to exist already."
        )
        self.txt_remote_input = QLineEdit()
        self.txt_remote_input.setPlaceholderText("mol.inp (optional)")
        self.txt_remote_input.setToolTip(
            "A file in that directory, which {input} and {stem} then stand for. Optional."
        )
        self.lbl_remote = QLabel(REMOTE_HINT)
        self.lbl_remote.setWordWrap(True)
        mark_muted(self.lbl_remote)

        check_row = QWidget()
        check_layout = QHBoxLayout(check_row)
        check_layout.setContentsMargins(0, 0, 0, 0)
        self.btn_check_remote = QPushButton("Check")
        self.btn_check_remote.setToolTip("Ask the host what is in that directory.")
        self.btn_check_remote.clicked.connect(self._check_remote_dir)
        check_layout.addWidget(self.btn_check_remote)
        check_layout.addStretch(1)

        form.addRow("Directory", self.txt_remote_dir)
        form.addRow("Input file there", self.txt_remote_input)
        form.addRow(check_row)
        form.addRow(self.lbl_remote)

        box.toggled.connect(self._on_remote_toggled)
        self.txt_remote_dir.textChanged.connect(self._refresh_preview)
        self.txt_remote_input.textChanged.connect(self._refresh_preview)
        return box

    def _on_remote_toggled(self, checked: bool) -> None:
        # Cleared on tick, restored on untick: Check writes its result into
        # this label, which would otherwise keep showing a stale hint.
        self.lbl_remote.setText("" if checked else REMOTE_HINT)
        self._update_batch_row()
        self._update_relay_row()
        self._refresh_preview()

    # --- structure relay -----------------------------------------------------

    def _build_structure_relay_box(self) -> QWidget:
        """Fill ``[prevfile]``/``[prevfile:.ext]`` tags with a previous job's
        own files, copied in on the host itself (same host only, no download
        and re-upload; the tag's meaning to the program is not this plugin's
        concern)."""
        box = QGroupBox(RELAY_TITLE)
        box.setCheckable(True)
        box.setChecked(False)
        box.setToolTip(
            "Copy a file from another job on this host into this one, and "
            "write its name wherever the input above says "
            f"{structure_relay.TAG_RE.pattern} -- an ORCA geometry, a "
            "Gaussian checkpoint, anything the input names by an extension.\n\n"
            "A job that has not finished yet can be picked too: this one is "
            "then chained to start only once it succeeds, so the file is "
            "there by the time the copy runs.\n\n"
            "Only jobs on the host selected above are offered: a file cannot "
            "be relayed onto a different machine without downloading and "
            "re-uploading it, which this does not do.\n\n"
            "Needs an input file, and neither batch mode nor 'Work already "
            "on the host', which have no single local file this could rewrite."
        )
        self.box_relay = box
        # Nothing to relay onto until there is an input file; _update_relay_row()
        # (called from add_files/prefill/etc) refines this later.
        box.setEnabled(False)
        form = QFormLayout(box)

        self.cmb_relay_source = QComboBox()
        self.cmb_relay_source.currentIndexChanged.connect(self._update_relay_status)
        form.addRow("Source job", self.cmb_relay_source)

        self.lbl_relay_status = QLabel("")
        self.lbl_relay_status.setWordWrap(True)
        mark_muted(self.lbl_relay_status)
        form.addRow(self.lbl_relay_status)

        box.toggled.connect(self._on_relay_toggled)
        return box

    def _update_relay_row(self) -> None:
        """The relay box needs a local file and nothing exotic.

        Reads ``chk_batch.isChecked()`` directly, not ``_batch_active()``: the
        two rows disable each other, so mid-toggle one is checked but
        momentarily disabled, and the guard must see through that to break
        the tie. The reason goes in the title, not only the tooltip, since Qt
        shows no tooltip for a disabled widget.
        """
        if not self.selected_files():
            reason = "add an input file first"
        elif self.box_remote.isChecked():
            reason = "not with work already on the host"
        elif self.chk_batch.isChecked():
            reason = "not with one job per file"
        else:
            reason = ""
        allowed = not reason
        self.box_relay.setEnabled(allowed)
        self.box_relay.setTitle(RELAY_TITLE if allowed else f"{RELAY_TITLE} - {reason}")
        if not allowed and self.box_relay.isChecked():
            self.box_relay.blockSignals(True)
            self.box_relay.setChecked(False)
            self.box_relay.blockSignals(False)
        if not self.box_relay.isChecked():
            # The title already carries the reason when there is one.
            self.lbl_relay_status.setText(RELAY_HINT if allowed else "")

    def _on_relay_toggled(self, checked: bool) -> None:
        if checked:
            self._reload_relay_sources()
        # Unconditionally: the batch row is disabled because this box is, so
        # unticking it must release the batch checkbox again.
        self._update_batch_row()
        self._refresh_preview()

    def _reload_relay_sources(self) -> None:
        """Refill the source-job dropdown with candidate jobs on this host."""
        host = self.current_host()
        current = self.cmb_relay_source.currentData()
        self.cmb_relay_source.blockSignals(True)
        self.cmb_relay_source.clear()
        jobs = structure_relay.candidate_jobs(
            self.store.jobs.values(), host_id=host.id if host else ""
        )
        for job in jobs:
            self.cmb_relay_source.addItem(job.name, job.id)
        if current:
            index = self.cmb_relay_source.findData(current)
            if index >= 0:
                self.cmb_relay_source.setCurrentIndex(index)
        self.cmb_relay_source.blockSignals(False)
        self._update_relay_status()

    def selected_relay_job(self) -> Optional[Job]:
        job_id = self.cmb_relay_source.currentData()
        return self.store.jobs.get(job_id) if job_id else None

    def _update_relay_status(self) -> None:
        """What will actually be filled in, read from the current input."""
        job = self.selected_relay_job()
        if job is None:
            # The dropdown, not the whole job list: jobs on other hosts, or
            # ones that failed, are not offered and so are not "other jobs".
            self.lbl_relay_status.setText(
                "" if self.cmb_relay_source.count() else "No other job on this host yet."
            )
            return
        files = self.selected_files()
        if not files:
            self.lbl_relay_status.setText("")
            return
        try:
            with open(files[0], "r", encoding="utf-8", errors="replace") as handle:
                text = handle.read()
        except OSError:
            self.lbl_relay_status.setText("")
            return
        tags = structure_relay.find_tags(text)
        if not tags:
            self.lbl_relay_status.setText(f"No {structure_relay.TAG_RE.pattern} tag found yet.")
            return
        resolved = sorted(
            {
                structure_relay.resolve_filename(job, match.group("ext"))
                for match in tags
                if match.group("ext")
            }
        )
        self.lbl_relay_status.setText(
            f"Will copy {', '.join(resolved)} from {job.name}." if resolved else ""
        )

    @staticmethod
    def _files_with_relay_tags(paths: Sequence[str]) -> List[str]:
        """Those of ``paths`` still carrying an unresolved ``[prevfile]`` tag.

        A file that cannot be opened is not reported: refusing to submit over
        a permissions error would be worse.
        """
        found: List[str] = []
        for path in paths or []:
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as handle:
                    text = handle.read()
            except OSError:
                continue
            if structure_relay.find_tags(text):
                found.append(path)
        return found

    def remote_dir(self) -> str:
        """The host directory to run in, or "" for a new one per job."""
        if not self.box_remote.isChecked():
            return ""
        return self.txt_remote_dir.text().strip()

    def remote_input(self) -> str:
        """A file already on the host standing in for the uploaded input."""
        if not self.box_remote.isChecked():
            return ""
        return self.txt_remote_input.text().strip()

    def _check_remote_dir(self) -> None:
        host = self.current_host()
        path = self.txt_remote_dir.text().strip()
        if host is None or not path:
            self.lbl_remote.setText("Enter the directory first.")
            return
        if not ensure_password(self.service, host, self):
            return
        self.lbl_remote.setText(f"Looking at {path} on {host.name}...")
        self.btn_check_remote.setEnabled(False)

        def done(names: List[str]) -> None:
            self.btn_check_remote.setEnabled(True)
            wanted = self.txt_remote_input.text().strip()
            if not names:
                self.lbl_remote.setText(f"{path} is there, but has no files in it.")
                return
            shown = ", ".join(names[:6]) + (", ..." if len(names) > 6 else "")
            text = f"{len(names)} file(s): {shown}"
            if wanted and wanted not in names:
                text += f"\nBut “{wanted}” is not one of them."
            self.lbl_remote.setText(text)

        def failed(message: str) -> None:
            self.btn_check_remote.setEnabled(True)
            self.lbl_remote.setText(message)

        self.service.list_remote_dir(host, path, done, failed, owner=self)

    def _build_resources_tab(self) -> QWidget:
        callbacks = {
            "_on_force_toggled": self._on_force_toggled,
            "_on_scan_resources_toggled": self._on_scan_resources_toggled,
            "_on_template_chosen": self._on_template_chosen,
            "_refresh_preview": self._refresh_preview,
        }
        self.resources = SubmissionResources(self.store, callbacks, self)
        self.btn_browse_download_root = self.resources.btn_browse_download_root
        self.chk_auto_download = self.resources.chk_auto_download
        self.chk_open_result = self.resources.chk_open_result
        self.chk_beside_input = self.resources.chk_beside_input
        self.chk_chain = self.resources.chk_chain
        self.chk_chain_any = self.resources.chk_chain_any
        self.chk_download_all = self.resources.chk_download_all
        self.chk_force = self.resources.chk_force
        self.chk_force_wait = self.resources.chk_force_wait
        self.chk_scan_resources = self.resources.chk_scan_resources
        self.chk_start_at = self.resources.chk_start_at
        self.cmb_template = self.resources.cmb_template
        self.command_row = self.resources.command_row
        self.dt_start_at = self.resources.dt_start_at
        self.lbl_chain = self.resources.lbl_chain
        self.lbl_scanned = self.resources.lbl_scanned
        self.spin_cpus = self.resources.spin_cpus
        self.spin_gpus = self.resources.spin_gpus
        self.spin_priority = self.resources.spin_priority
        self.spin_nodes = self.resources.spin_nodes
        self.spin_ntasks = self.resources.spin_ntasks
        self.spin_ntasks.valueChanged.connect(self._on_ntasks_changed)
        self.txt_account = self.resources.txt_account
        self.txt_command = self.resources.txt_command
        self.txt_download_root = self.resources.txt_download_root
        self.txt_extra = self.resources.txt_extra
        self.txt_globs = self.resources.txt_globs
        self.txt_memory = self.resources.txt_memory
        self.txt_modules = self.resources.txt_modules
        self.txt_pre = self.resources.txt_pre
        self.txt_queue = self.resources.txt_queue
        self.txt_submit_options = self.resources.txt_submit_options
        self.txt_walltime = self.resources.txt_walltime
        return self.resources

    def _browse_download_root(self) -> None:
        return self.resources._browse_download_root()

    def _on_auto_download_toggled(self, checked: bool) -> None:
        return self.resources._on_auto_download_toggled(checked)

    def _build_preview_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        self.lbl_preview_hint = QLabel(
            "This exact script is uploaded and submitted. However it ends, it writes "
            "its exit code to a file, which is how the plugin detects completion."
        )
        self.lbl_preview_hint.setWordWrap(True)
        self.txt_preview = QPlainTextEdit()
        self.txt_preview.setReadOnly(True)
        # As the Details dialog shows it: a script reads by its columns, and a
        # wrapped trap line looks like two commands.
        self.txt_preview.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.txt_preview.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.lbl_submit_line = QLabel("")
        self.lbl_submit_line.setWordWrap(True)
        self.lbl_submit_line.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.lbl_preview_hint)
        layout.addWidget(self.lbl_submit_line)
        layout.addWidget(self.txt_preview)
        return page

    # --- data ---------------------------------------------------------------

    def _reload_hosts(self) -> None:
        """Fill the host list, opening on the one submitted to last time (a
        prefilled host from Resubmit/handoff still wins, applied after this)."""
        self.cmb_host.blockSignals(True)
        self.cmb_host.clear()
        # A host switched off in the Hosts dialog is skipped here, as it is
        # by the monitor: it is kept only so it need not be set up again.
        for host in self.store.host_list():
            if not host.enabled:
                continue
            self.cmb_host.addItem(f"{host.name} ({host.target})", host.id)
        remembered = self.cmb_host.findData(self.store.get_pref("last_host_id", "") or "")
        if remembered >= 0:
            self.cmb_host.setCurrentIndex(remembered)
        self.cmb_host.blockSignals(False)
        self._on_host_changed()

    def current_host(self) -> Optional[HostProfile]:
        return self.store.hosts.get(self.cmb_host.currentData())

    def _on_host_changed(self) -> None:
        host = self.current_host()
        self.cmb_preset.blockSignals(True)
        self.cmb_preset.clear()
        self.cmb_preset.addItem("(new preset)", "")
        if host is not None:
            for preset in self.store.presets_for_host(host.id):
                self.cmb_preset.addItem(preset.name, preset.id)
        self.cmb_preset.blockSignals(False)
        # A Job Server job may reserve no cores, for a script that only waits;
        # a queue system rejects a request for none.
        self.spin_cpus.setMinimum(0 if host is not None and host.is_job_server else 1)
        # No preset is picked for the user unless Settings asks for one:
        # selecting the first one silently overwrote the form, including a
        # resubmitted job's own settings.
        remembered = (
            self.store.remembered_preset(host.id)
            if host is not None and not self._explicit_preset
            else None
        )
        index = self.cmb_preset.findData(remembered.id) if remembered is not None else -1
        if index > 0:
            self.cmb_preset.setCurrentIndex(index)
        else:
            self._on_preset_changed()
            # SLURM wants an ORCA input's cores as tasks, the others do not.
            self._rescan_cores()
        templates = getattr(self, "templates", None)
        if templates is not None:
            templates.follow_host()
            templates._reload_templates()
        self._update_queue_fields()
        self._update_force_row()
        self._update_chain_row()
        # Relay candidates are host-scoped; re-filter now so the dropdown is
        # never stale by the time it is opened, even while unchecked.
        self._reload_relay_sources()

    def _update_queue_fields(self) -> None:
        """Grey the fields this host's scheduler has no queue to read.

        Cores and memory stay live: the helper queue schedules on them, and
        the command template can spell them.
        """
        host = self.current_host()
        try:
            scheduler = get_scheduler(host.scheduler) if host else None
        except ValueError:
            scheduler = None
        live = scheduler is None or scheduler.queue_directives
        reason = (
            f"{scheduler.label if scheduler else 'This host'} has no queue to read it. "
            "Cores and memory still matter."
        )
        for widget in (
            self.txt_queue,
            self.txt_account,
            self.txt_walltime,
            self.spin_nodes,
            self.txt_extra,
            self.txt_submit_options,
        ):
            widget.setEnabled(live)
            self._set_reason_tooltip(widget, "" if live else reason)
        # A PowerShell job script has no module command: Modules would only be
        # written into it as comments.
        windows = bool(scheduler and scheduler.name == "windows")
        self.txt_modules.setEnabled(not windows)
        self._set_reason_tooltip(
            self.txt_modules,
            "Windows hosts have no module command; put setup in Pre-commands." if windows else "",
        )
        name = scheduler.name if scheduler else ""
        modules, pre, extra = _SHELL_PLACEHOLDERS.get(name, _SHELL_PLACEHOLDERS["slurm"])
        self.txt_modules.setPlaceholderText(modules)
        self.txt_pre.setPlaceholderText(pre)
        self.txt_extra.setPlaceholderText(extra)

    @staticmethod
    def _set_reason_tooltip(widget, reason: str) -> None:
        """Show ``reason`` while it applies, and the widget's own tooltip after.

        The own tooltip is kept on first use: replacing it outright left a
        SLURM host saying "has no queue" once a queue-less host had been picked.
        """
        own = widget.property("_own_tooltip")
        if own is None:
            own = widget.toolTip()
            widget.setProperty("_own_tooltip", own)
        widget.setToolTip(reason or own)

    #: How each scheduler is told to wait, for the hint under the checkbox.
    _CHAIN_MECHANISM: ClassVar[dict] = {
        "slurm": "--dependency=afterok",
        "pbs": "-W depend=afterok",
        "sge": "-hold_jid",
        "shell": "the wrapper waits for its process",
        "windows": "the wrapper waits for its process",
    }

    def slot_limit(self) -> int:
        """How many jobs this host may run at once; 0 for no limit."""
        host = self.current_host()
        if host is None:
            return 0
        return max(0, int(host.max_concurrent or 0))

    def _update_force_row(self) -> None:
        """Offer helper-queue controls only on applicable hosts."""
        host = self.current_host()
        priority_enabled = bool(host and host.uses_remote_runner)
        self.resources.lbl_priority.setVisible(priority_enabled)
        self.spin_priority.setVisible(priority_enabled)
        offered = host is not None and host.scheduler in (SCHEDULER_SHELL, SCHEDULER_WINDOWS)
        if not offered:
            self.chk_force.setChecked(False)
        self.chk_force.setVisible(offered)
        self.chk_force_wait.setVisible(priority_enabled and self.chk_force.isChecked())
        if host is not None and host.uses_remote_runner:
            self.chk_force.setToolTip(
                f"Start this job the moment it reaches {host.name}: ahead of every job "
                "waiting there, and past the job limit and the core and memory budgets. "
                "For a small, short job -- it shares the machine with what is running."
            )
        else:
            self.chk_force.setToolTip(
                "Start this job straight away instead of queueing it behind another "
                "job on this host. For a small, short job -- it shares the machine "
                "with what is running."
            )

    def force_requested(self) -> bool:
        return not self.chk_force.isHidden() and self.chk_force.isChecked()

    def force_wait_requested(self) -> bool:
        host = self.current_host()
        return bool(
            host
            and host.uses_remote_runner
            and self.force_requested()
            and self.chk_force_wait.isChecked()
        )

    def _on_force_toggled(self, checked: bool) -> None:
        checked = self.force_requested()
        host = self.current_host()
        self.chk_force_wait.setVisible(bool(checked and host and host.uses_remote_runner))
        # "Now" and "not before six" cannot both hold.
        if checked:
            self.chk_start_at.setChecked(False)
        self.chk_start_at.setEnabled(not checked)
        self._update_chain_row()
        self._refresh_preview()

    def _update_chain_row(self) -> None:
        """Every scheduler can chain; only the mechanism differs."""
        host = self.current_host()
        if host is not None and self.force_requested():
            # Forced jobs use a separate optional dependency on the forced lane.
            self.chk_chain.setVisible(False)
            self.chk_chain_any.setVisible(False)
            self.lbl_chain.setVisible(True)
            if self.force_wait_requested():
                predecessor = self.store.forced_tail(host.id)
                self.lbl_chain.setText(
                    f"Waits until {predecessor.name} ends, then starts past the host limits."
                    if predecessor
                    else "No previous forced job on this host; starts immediately."
                )
                return
            waiting = len(self.store.runnable_jobs(host.id))
            self.lbl_chain.setText(
                f"Starts as soon as it reaches {host.name}, ahead of the {waiting} "
                "job(s) there now and past every limit set for the host."
            )
            return
        predecessor = self.chain_predecessor()
        try:
            scheduler = get_scheduler(host.scheduler) if host else None
        except ValueError:
            scheduler = None
        chainable = scheduler is not None and scheduler.supports_chaining
        limit = self.slot_limit()

        if host is not None and host.uses_remote_runner:
            # The helper queue already schedules on cores and memory, so
            # chaining is off by default here (it stays available for a
            # sequence that really does depend on the job before it).
            self.chk_chain.setVisible(chainable)
            self.chk_chain.setEnabled(chainable and predecessor is not None)
            if self._chain_reset_for != host.id:
                self._chain_reset_for = host.id
                self.chk_chain.setChecked(False)
            self.chk_chain_any.setVisible(False)
            self.lbl_chain.setVisible(True)
            waiting = len(self.store.runnable_jobs(host.id))
            tail = (
                "Tick above only if this job needs the previous one to finish first."
                if predecessor is not None
                else NOTHING_TO_FOLLOW
            )
            self.lbl_chain.setText(
                f"The queue on {host.name} decides when this starts: it runs what fits "
                f"in the cores and memory it has ({waiting} job(s) there now). " + tail
            )
            return

        self._chain_reset_for = ""
        # A limit the user can untick is not a limit, so where one is set the
        # host decides and the manual controls step aside.
        self.chk_chain.setVisible(chainable and not limit)
        self.chk_chain.setEnabled(chainable and not limit and predecessor is not None)
        # Only offered where afterok/afterany differ: SGE and the no-queue
        # mode already release on any predecessor outcome.
        conditional = chainable and not limit and not scheduler.chain_releases_on_failure
        self.chk_chain_any.setVisible(conditional)
        self.chk_chain_any.setEnabled(conditional and self.chk_chain.isEnabled())
        self.lbl_chain.setVisible(chainable)
        if not chainable:
            return

        if limit:
            running = len(self.store.chain_lanes(host.id))
            if predecessor is None:
                self.lbl_chain.setText(
                    f"{host.name} runs at most {limit} at a time "
                    f"({running} of {limit} in use): this job starts straight away."
                )
            else:
                self.lbl_chain.setText(
                    f"{host.name} runs at most {limit} at a time (all {limit} in use): "
                    f"this job waits for “{predecessor.name}” and starts when that slot frees."
                )
            return

        if predecessor is None:
            self.lbl_chain.setText(NOTHING_TO_FOLLOW)
            return
        how = self._CHAIN_MECHANISM.get(host.scheduler, "") if host else ""
        self.lbl_chain.setText(
            f"Would start after “{predecessor.name}” "
            f"({predecessor.remote_job_id or 'not yet submitted'}) finishes"
            + (f", via {how}." if how else ".")
        )

    def chain_requested(self) -> bool:
        """One predicate for both the preview and the submission, so the two
        can never disagree about whether a dependency applies."""
        if self.force_requested():
            return False
        if self.slot_limit():
            return self.chain_predecessor() is not None
        # isHidden(), not isVisible(): a widget on a tab the user switched away
        # from reads as not "visible", which would drop the dependency for
        # anyone checking Script preview before pressing Submit.
        return (
            not self.chk_chain.isHidden()
            and self.chk_chain.isEnabled()
            and self.chk_chain.isChecked()
            and self.chain_predecessor() is not None
        )

    def chain_any_requested(self) -> bool:
        """True for an ``afterany`` dependency rather than ``afterok``."""
        if self.slot_limit():
            # afterok would let one failure strand a whole lane of otherwise
            # unrelated jobs, which a slot limit is not meant to do.
            return self.chain_requested()
        return (
            self.chain_requested()
            and not self.chk_chain_any.isHidden()
            and self.chk_chain_any.isEnabled()
            and self.chk_chain_any.isChecked()
        )

    def selected_start_time(self) -> float:
        """Epoch second the job must not start before, or 0 for "now"."""
        if not self.chk_start_at.isChecked():
            return 0.0
        return float(self.dt_start_at.dateTime().toSecsSinceEpoch())

    def chain_predecessor(self) -> Optional["Job"]:
        """The job this one would queue behind, or None to start now."""
        host = self.current_host()
        if host is None:
            return None
        limit = self.slot_limit()
        if limit:
            # Join the shortest lane, so N submissions balance across the
            # limit's lanes instead of forming one long chain.
            return self.store.chain_lane_tail(host.id, limit)
        return self.store.chain_tail(host.id)

    def _sync_default_star(self) -> None:
        """Show whether the selected preset is its host's default."""
        host = self.current_host()
        preset_id = self.cmb_preset.currentData() or ""
        self.btn_default_preset.setEnabled(bool(host and preset_id))
        self.btn_default_preset.setChecked(
            bool(host and preset_id and self.store.default_preset_id(host.id) == preset_id)
        )
        self.btn_default_preset.setToolTip(self._default_star_tip())

    #: Said wherever the star is used while Settings does not open on it.
    STAR_NEEDS_SETTING = (
        "New submissions open on it only when Settings > Submit > "
        '"New submission starts from" is set to the host\'s default preset.'
    )

    def _star_in_use(self) -> bool:
        return self.store.get_pref("submit_start_from", "default") == "default"

    def _default_star_tip(self) -> str:
        tip = "Make this preset the host's default."
        if self._star_in_use():
            return tip + " New submissions to this host open on it."
        return tip + " " + self.STAR_NEEDS_SETTING + " It is not set to that now."

    def _label_default_star(self, checked: bool) -> None:
        self.btn_default_preset.setText(("★" if checked else "☆") + " Default")

    def _toggle_default_preset(self, checked: bool) -> None:
        host = self.current_host()
        preset_id = self.cmb_preset.currentData() or ""
        if host is None or not preset_id:
            self.btn_default_preset.setChecked(False)
            return
        self.store.set_default_preset(host.id, preset_id if checked else "")
        if checked and not self._star_in_use():
            # The star is saved either way; without the setting it does nothing
            # visible, which read as the star not working.
            self.service.message.emit(
                f"{self.cmb_preset.currentText()} is {host.name}'s default preset. "
                + self.STAR_NEEDS_SETTING
            )

    def _on_preset_changed(self) -> None:
        preset = self.store.presets.get(self.cmb_preset.currentData())
        self.btn_delete_preset.setEnabled(preset is not None)
        self._sync_default_star()
        if preset is not None:
            self._apply_preset(preset)
            files = self.selected_files()
            if files:
                self._apply_scanned_resources(files[0])
        self._refresh_preview()

    def _apply_preset(self, preset: SubmitPreset) -> None:
        self.txt_queue.setText(preset.queue)
        self.txt_account.setText(preset.account)
        self.txt_walltime.setText(preset.walltime)
        set_spin_value(self.spin_nodes, int(preset.nodes or 1), extend=True)
        self._write_ntasks(int(preset.ntasks or 1))
        self._preset_ntasks = self.spin_ntasks.value()
        self._ntasks_by_hand = False
        cpus = preset.cpus_per_task
        cpus = 1 if cpus is None else int(cpus)
        set_spin_value(self.spin_cpus, max(cpus, self.spin_cpus.minimum()), extend=True)
        self.txt_memory.setText(preset.memory)
        set_spin_value(self.spin_gpus, max(0, int(preset.gpus or 0)), extend=True)
        self._preset_cpus = self.spin_cpus.value()
        self._preset_memory = self.txt_memory.text().strip()
        self._scanned_cpus = 0
        self._scanned_memory = ""
        self.spin_priority.setValue(preset.priority)
        self.txt_modules.setPlainText("\n".join(preset.modules or []))
        self.txt_pre.setPlainText("\n".join(preset.pre_commands or []))
        self.txt_extra.setPlainText("\n".join(preset.extra_directives or []))
        self.txt_submit_options.setText(preset.submit_options or "")
        self.txt_command.setText(preset.command_template)
        self.txt_globs.setText(", ".join(preset.fetch_globs or []))
        if getattr(self, "templates", None) is not None:
            self.templates.note_globs_baseline()
        if preset.name in ("default", ""):
            self.chk_auto_download.setChecked(bool(self.store.get_pref("auto_download", False)))
        else:
            self.chk_auto_download.setChecked(bool(preset.auto_download))
        self.chk_open_result.setChecked(bool(preset.open_result))

    def collect_preset(self) -> SubmitPreset:
        host = self.current_host()
        globs = [g.strip() for g in self.txt_globs.text().split(",") if g.strip()]

        preset = SubmitPreset(
            host_id=host.id if host else "",
            name=self.cmb_preset.currentText() or "default",
            queue=self.txt_queue.text().strip(),
            account=self.txt_account.text().strip(),
            walltime=self.txt_walltime.text().strip(),
            nodes=int(self.spin_nodes.value()),
            ntasks=int(self.spin_ntasks.value()),
            cpus_per_task=int(self.spin_cpus.value()),
            memory=self.txt_memory.text().strip(),
            gpus=int(self.spin_gpus.value()),
            priority=(self.spin_priority.value() if host and host.uses_remote_runner else 0),
            modules=[m.strip() for m in self.txt_modules.toPlainText().splitlines() if m.strip()],
            pre_commands=[c.strip() for c in self.txt_pre.toPlainText().splitlines() if c.strip()],
            extra_directives=[
                d.strip() for d in self.txt_extra.toPlainText().splitlines() if d.strip()
            ],
            command_template=self.txt_command.text(),
            submit_options=self.txt_submit_options.text().strip(),
            fetch_globs=globs,
            auto_download=bool(self.chk_auto_download.isChecked()),
            open_result=bool(self.chk_open_result.isChecked()),
        )
        return preset

    # --- command templates --------------------------------------------------

    def _reload_templates(self) -> None:
        """Refill the dropdown, most likely program first for these inputs."""
        return self.templates._reload_templates()

    def _on_template_chosen(self, index: int) -> None:
        return self.templates._on_template_chosen(index)

    def _apply_template_globs(self, template: CommandTemplate) -> None:
        """Take the fetch patterns from the program that was just chosen.

        Never over a list the user has edited: a filled field is a decision.
        """
        return self.templates._apply_template_globs(template)

    def _set_default_for_extension(self) -> None:
        """Make this command what an input of that extension gets from now on."""
        return self.templates._set_default_for_extension()

    def _save_user_template(self, this_host: bool = False) -> None:
        return self.templates._save_user_template(this_host)

    def _delete_user_template(self) -> None:
        return self.templates._delete_user_template()

    def _manage_templates(self) -> None:
        return self.templates._manage_templates()

    def _apply_suggested_template(self, force: bool = False) -> None:
        """Fill an empty command from the input's extension; if force=True, overwrites."""
        return self.templates._apply_suggested_template(force)

    # --- files --------------------------------------------------------------

    def selected_files(self) -> List[str]:
        return self.file_table.paths()

    def _on_host_picked_by_user(self, _index: int) -> None:
        self._host_chosen_by_user = True

    @staticmethod
    def _resource_overrun(host: HostProfile, preset: SubmitPreset) -> str:
        """Why this job cannot fit on this host, or "" when it can.

        Only where the capacity is actually known: a host running the helper
        queue with a typed-in (not detected) budget. A real cluster enforces
        its own limits, so nothing is refused there. Asking for more than the
        whole budget is not a job that waits -- the helper clamps the request
        and runs it anyway with fewer cores/memory than it was told it had.
        """
        if host is None or not host.uses_remote_runner or host.runner_detect:
            return ""
        cores = int(host.runner_cores or 0)
        memory = int(host.runner_memory_mb or 0)
        wanted_cores = requested_cores(preset)
        wanted_memory = requested_memory_mb(preset)
        if cores and wanted_cores > cores:
            return (
                f"This job asks for {wanted_cores} cores, but {host.name} has "
                f"{cores} to give.\n\nLower the CPUs, or raise 'Cores available' "
                "for this host under Hosts..."
            )
        if memory and wanted_memory > memory:
            return (
                f"This job asks for {input_scan.format_memory(wanted_memory)} of memory, but "
                f"{host.name} has {input_scan.format_memory(memory)} to give.\n\nLower the "
                "memory, or raise 'Memory available' for this host under Hosts..."
            )
        # Unlike cores, none to give is a budget too: the helper would
        # otherwise start the job on a host without GPUs and CUDA would fail.
        wanted_gpus = int(preset.gpus or 0)
        gpus = int(getattr(host, "runner_gpus", 0) or 0)
        if wanted_gpus > gpus:
            return (
                f"This job asks for {wanted_gpus} GPU{'s' if wanted_gpus != 1 else ''}, but "
                f"{host.name} has {gpus} to give.\n\nLower the GPUs, or raise 'GPUs "
                "available' for this host under Hosts..."
            )
        return ""

    def _detect_host_from_path(self, path: str) -> bool:
        """Switch to the host whose local mirror holds ``path``. True if moved.

        Never over a deliberate choice, and never away from a host that
        already owns the file (two profiles mirroring the same share should
        not fight over it).
        """
        if self._host_chosen_by_user or not path:
            return False
        current = self.current_host()
        owner = self.store.host_for_local_path(path, prefer_id=current.id if current else "")
        if owner is None:
            return False
        if current is not None and current.id == owner.id:
            return False
        index = self.cmb_host.findData(owner.id)
        if index < 0:
            return False
        self.cmb_host.setCurrentIndex(index)
        self.service.message.emit(
            f"{os.path.basename(path)} is inside {owner.name}'s local mirror, so it was selected."
        )
        return True

    def _add_files(self) -> None:
        start = self.store.get_pref("last_input_dir", "") or ""
        chosen = self.store.get_pref("input_filter", "") or INPUT_FILTERS[0]
        if chosen not in INPUT_FILTERS:
            # A filter saved by a version that offered different ones.
            chosen = INPUT_FILTERS[0]
        paths, used = QFileDialog.getOpenFileNames(
            self, "Select input files", start, INPUT_FILTER, chosen
        )
        if used:
            self.store.set_pref("input_filter", used)
        self.add_files(paths or [])

    def add_files(self, paths: Sequence[str], batch: Optional[bool] = None) -> None:
        """Add input files from the picker or a drop, then name the job, pick
        a command template and refresh the preview.

        ``batch`` sets the "one job per file" checkbox where it is not None.
        The file picker and a drop leave it alone: files added to this window
        are building one job's input list.
        """
        seen = {os.path.normcase(os.path.abspath(p)) for p in self.selected_files()}
        added = []
        for path in paths or []:
            if not path:
                continue
            path = os.path.abspath(os.path.expanduser(path))
            key = os.path.normcase(path)
            if key not in seen:
                added.append(path)
                seen.add(key)
        for path in added:
            self.file_table.add_path(path)
        if added:
            self.file_table.selectRow(self.file_table.rowCount() - len(added))
            self.lbl_file_message.setText(
                f"Added {len(added)} file(s). {self.file_table.rowCount()} total."
            )
            self.store.set_pref("last_input_dir", os.path.dirname(added[0]))
            if not self.txt_job_name.text().strip():
                self.txt_job_name.setText(os.path.splitext(os.path.basename(added[0]))[0])
            # Before the resource scan, so the numbers are checked against the
            # host the file actually belongs to.
            self._detect_host_from_path(added[0])
            self._apply_scanned_resources(added[0])
        self._update_batch_row()
        self._update_relay_row()
        if batch is not None:
            self.chk_batch.setChecked(bool(batch))
        self._reload_templates()
        self._apply_suggested_template()
        self._refresh_preview()

    def _apply_scanned_resources(self, path: str) -> None:
        """Fill Memory and CPUs from what the input file already asks for.

        Only while the scan box is ticked, and only into a field still at its
        default -- a value already there is a decision. Never touches the
        command line or the input file.
        """
        if not self.chk_scan_resources.isChecked():
            return
        found = input_scan.scan(path)
        self._resource_scan_error = ""
        if found.cores > 2**31 - 1:
            self._resource_scan_error = "Input CPU request is outside the supported range. Untick resource scanning and review the request."
            self.lbl_scanned.setText(self._resource_scan_error)
            self.lbl_scanned.setVisible(True)
            return
        if (
            not found.memory_mb
            and self._scanned_memory
            and self.txt_memory.text().strip() == self._scanned_memory
        ):
            self.txt_memory.setText(self._preset_memory)
            self._scanned_memory = ""
        if not found.cores and self._scanned_cpus and self.spin_cpus.value() == self._scanned_cpus:
            set_spin_value(self.spin_cpus, max(self._preset_cpus, 1), extend=True)
            self._scanned_cpus = 0
            self._write_ntasks(self._base_ntasks())
        self.lbl_scanned.setVisible(False)
        if not found.found:
            return
        filled = []
        rounded = ""
        memory = self.txt_memory.text().strip()
        if found.memory_mb and self._scan_may_replace_memory(memory):
            processes = self._base_ntasks() * self.spin_cpus.value()
            self._scanned_memory = input_scan.format_memory(found.total_memory_mb(processes))
            self.txt_memory.setText(self._scanned_memory)
            each = f" for {processes} processes" if found.per_process and processes > 1 else ""
            filled.append(f"memory {self._scanned_memory}{each}")
        cpus = self.spin_cpus.value()
        if found.cores > 0 and self._scan_may_replace_cpus(cpus):
            ntasks, cpus = self._split_cores(self.current_host(), found, self._base_ntasks())
            if ntasks == 1:
                filled.append(f"{cpus} CPUs")
            else:
                each = "" if cpus == 1 else f" with {cpus} CPUs each"
                filled.append(f"{found.cores} cores as {ntasks} tasks{each}")
            rounded = self._rounded_up(found, ntasks, cpus)
            self._write_ntasks(ntasks)
            self._scanned_cpus = cpus
            set_spin_value(self.spin_cpus, cpus, extend=True)
        if filled:
            self.lbl_scanned.setText(
                f"Read from the {found.program} input: {', '.join(filled)}. "
                f"{rounded}Untick to enter them by hand."
            )
            self.lbl_scanned.setVisible(True)

    def _split_cores(self, host: Optional[HostProfile], found, ntasks: int):
        """An input's cores as (tasks, CPUs per task) on ``host``.

        ORCA starts its own mpirun, and under SLURM Open MPI takes one slot per
        task whatever --cpus-per-task says: with one task it stopped with "not
        enough slots available". Tasks typed by hand stay as they are.
        """
        as_tasks = (
            host is not None
            and not host.is_job_server
            and host.scheduler == SCHEDULER_SLURM
            and found.program == "ORCA"
            and not self._ntasks_by_hand
        )
        return input_scan.split_cores(found.cores, ntasks, as_tasks)

    @staticmethod
    def _rounded_up(found, ntasks: int, cpus: int) -> str:
        """What to say when the tasks cannot share the cores evenly, or ""."""
        if ntasks * cpus <= found.cores:
            return ""
        return (
            f"{ntasks} tasks cannot share {found.cores} core(s) evenly, so "
            f"{ntasks * cpus} are requested; change Tasks for an exact request. "
        )

    def _base_ntasks(self) -> int:
        """Tasks as the user or the preset has it, without what a scan wrote."""
        return self.spin_ntasks.value() if self._ntasks_by_hand else self._preset_ntasks

    def _write_ntasks(self, value: int) -> None:
        """Set Tasks without it counting as a change made by hand."""
        self._writing_ntasks = True
        try:
            set_spin_value(self.spin_ntasks, value, extend=True)
        finally:
            self._writing_ntasks = False

    def _on_ntasks_changed(self, _value: int) -> None:
        if self._writing_ntasks:
            return
        self._ntasks_by_hand = True
        self._rescan_cores()

    def _rescan_cores(self) -> None:
        """Share the input's cores out again after Tasks or the host changed.

        Only numbers the scan wrote: a resubmitted job keeps the ones it ran
        with until a file is added. Memory is among them, because NWChem's is
        for each process.
        """
        files = self.selected_files()
        cores = self._scanned_cpus and self.spin_cpus.value() == self._scanned_cpus
        memory = self._scanned_memory and self.txt_memory.text().strip() == self._scanned_memory
        if files and (cores or memory):
            self._apply_scanned_resources(files[0])

    def _scan_may_replace_memory(self, memory: str) -> bool:
        """Empty, or put there by a scan or a preset rather than typed."""
        return not memory or memory in (self._scanned_memory, self._preset_memory)

    def _scan_may_replace_cpus(self, cpus: int) -> bool:
        return cpus <= 1 or cpus in (self._scanned_cpus, self._preset_cpus)

    def _on_scan_resources_toggled(self, checked: bool) -> None:
        """Disable/enable the inputs, and act on it for the file already chosen."""
        self.spin_cpus.setEnabled(not checked)
        self.txt_memory.setEnabled(not checked)
        if not checked:
            self.lbl_scanned.setVisible(False)
            return
        files = self.selected_files()
        if files:
            self._apply_scanned_resources(files[0])

    # --- drops ---------------------------------------------------------------

    @staticmethod
    def dropped_files(event) -> List[str]:
        """Local file paths in a drag event; empty for anything else."""
        mime = event.mimeData()
        if not mime.hasUrls():
            return []
        # toLocalFile() returns forward slashes on Windows; normalise once.
        return [
            os.path.normpath(url.toLocalFile())
            for url in mime.urls()
            if url.isLocalFile() and os.path.isfile(url.toLocalFile())
        ]

    def dragEnterEvent(self, event) -> None:
        if self.dropped_files(event):
            accept_drop_as_copy(event)
        else:
            event.ignore()

    dragMoveEvent = dragEnterEvent

    def dropEvent(self, event) -> None:
        paths = self.dropped_files(event)
        if not paths:
            event.ignore()
            return
        if not accept_drop_as_copy(event):
            return
        # This form is one job, so whatever lands on it is that job's input.
        self.add_files(primary_first(paths))

    def _update_file_selection(self) -> None:
        return self.file_panel._update_file_selection()

    def _add_pasted_paths(self) -> None:
        return self.file_panel._add_pasted_paths()

    def _files_reordered(self) -> None:
        self._update_file_selection()
        self._update_batch_row()
        self._update_relay_row()
        self._reload_templates()
        files = self.selected_files()
        if files:
            self._apply_scanned_resources(files[0])
        else:
            self.lbl_scanned.hide()
        self._refresh_preview()

    def _move_files(self, offset: int) -> None:
        return self.file_panel._move_files(offset)

    def _remove_file(self) -> None:
        return self.file_panel._remove_file()

    # --- preview ------------------------------------------------------------

    def _batch_active(self) -> bool:
        return self.chk_batch.isEnabled() and self.chk_batch.isChecked()

    def _update_batch_row(self) -> None:
        """Show the batch checkbox only where it means something: more than one
        file, and not "work already on the host" (which names one file for
        ``{input}``, which a batch has no single answer for)."""
        files = self.selected_files()
        if self.box_remote.isChecked():
            reason = "not with work already on the host"
        elif self.box_relay.isChecked():
            reason = "not while reusing another job's file"
        else:
            reason = ""
        allowed = len(files) > 1 and not reason
        self.chk_batch.setVisible(len(files) > 1)
        self.chk_batch.setEnabled(allowed)
        self.chk_batch.setText(BATCH_TEXT if allowed else f"{BATCH_TEXT} - {reason}")
        if not allowed and self.chk_batch.isChecked():
            self.chk_batch.blockSignals(True)
            self.chk_batch.setChecked(False)
            self.chk_batch.blockSignals(False)
        self.btn_submit.setText(f"Submit {len(files)} Jobs" if self._batch_active() else "Submit")

    def _on_batch_toggled(self, checked: bool) -> None:
        if checked and self.chk_chain.isChecked():
            # A batch runs calculations independently; chaining would
            # serialise it. Off by default, not forced.
            self.chk_chain.setChecked(False)
        self.btn_submit.setText(
            f"Submit {len(self.selected_files())} Jobs" if checked else "Submit"
        )
        self._update_relay_row()
        self._refresh_preview()

    def _refresh_preview(self) -> None:
        host = self.current_host()
        self.lbl_submit_line.setText("")
        if host is None:
            self.txt_preview.setPlainText("Add a host profile first (Hosts...).")
            return
        files = self.selected_files()
        if self._batch_active():
            self.lbl_preview_hint.setText(
                f"{len(files)} separate jobs will be submitted, one per file, each "
                "running this script. Shown below for the first file."
            )
        else:
            self.lbl_preview_hint.setText(
                "This exact script is uploaded and submitted. However it ends, it writes "
                "its exit code to a file, which is how the plugin detects completion."
            )
        input_name = self.remote_input() or (os.path.basename(files[0]) if files else "")
        if not input_name and not self.remote_dir():
            # Nothing chosen yet: show a job with an input, not an empty command.
            input_name = "input.inp"
        try:
            scheduler = get_scheduler(host.scheduler)
        except ValueError as exc:
            self.txt_preview.setPlainText(str(exc))
            return
        predecessor = self.chain_predecessor() if self.chain_requested() else None
        name = self.txt_job_name.text().strip() or "moleditpy_job"
        if self._batch_active() and files:
            # A batch job is named after its own file's stem, not the field.
            name = os.path.splitext(os.path.basename(files[0]))[0]
        preset = self.collect_preset()
        # Same construction submitting uses, so the preview shows the real cd
        # target (bar the timestamp) -- and the same {jobdir} on the submit line.
        remote_dir = self.remote_dir() or make_remote_dir(host, name)
        script = scheduler.build_script(
            name,
            preset,
            input_name,
            "job.log",
            run_after=(predecessor.remote_job_id if predecessor else ""),
            run_after_any=self.chain_any_requested(),
            start_after=self.selected_start_time(),
            remote_dir=remote_dir,
            preamble=host.environment_commands(),
            input_files=self._numbered_names(files),
        )
        self.txt_preview.setPlainText(script)
        self.lbl_submit_line.setText(
            self._submit_line(host, scheduler, preset, input_name, name, remote_dir)
        )

    def _numbered_names(self, files: Sequence[str]) -> List[str]:
        """What {1}, {2}, ... stand for: the list in order, or each batch job's own file."""
        names = [os.path.basename(path) for path in files]
        return names[:1] if self._batch_active() else names

    def _submit_line(
        self,
        host: HostProfile,
        scheduler,
        preset: SubmitPreset,
        input_name: str,
        name: str,
        remote_dir: str,
    ) -> str:
        """The command that hands the script to the queue, as the preview
        shows it: the script alone hid where the submit options go, and a
        stray quote in them would otherwise surface only at submission."""
        if not scheduler.queue_directives:
            return ""
        try:
            words = submit_arguments(
                host.submit_options,
                preset.submit_options,
                substitute=lambda word: format_command(
                    word,
                    input_name,
                    preset,
                    sanitize_name(name),
                    remote_dir,
                    self._numbered_names(self.selected_files()),
                ),
            )
        except ValueError as exc:
            return f"Submit options could not be read: {exc}"
        return "Submitted with: " + scheduler.submit_command(scheduler.script_name, "", words)

    # --- actions ------------------------------------------------------------

    def _save_preset(self) -> None:
        host = self.current_host()
        if host is None:
            return
        preset = self.collect_preset()
        existing_id = self.cmb_preset.currentData()
        if existing_id:
            preset.id = existing_id
            preset.name = self.cmb_preset.currentText()
        else:
            default_name = self.txt_job_name.text().strip()
            name, accepted = QInputDialog.getText(
                self,
                "Save preset",
                "Name for this preset:",
                text=default_name,
            )
            if not accepted or not name.strip():
                return
            preset.name = name.strip()
        self.store.add_preset(preset)
        self._on_host_changed()
        index = self.cmb_preset.findData(preset.id)
        if index >= 0:
            self.cmb_preset.setCurrentIndex(index)

    def _delete_preset(self) -> None:
        preset = self.store.presets.get(self.cmb_preset.currentData())
        if preset is None:
            return
        confirm = QMessageBox.question(self, "Delete preset", f"Delete preset '{preset.name}'?")
        if confirm != QMessageBox.StandardButton.Yes:
            return
        self.store.remove_preset(preset.id)
        # Drop just that entry and land on "(new preset)": rebuilding through
        # _on_host_changed would select and apply the next preset, replacing
        # the form the user was looking at.
        self.cmb_preset.blockSignals(True)
        self.cmb_preset.removeItem(self.cmb_preset.currentIndex())
        self.cmb_preset.setCurrentIndex(0)
        self.cmb_preset.blockSignals(False)
        self.btn_delete_preset.setEnabled(False)
        if self.store.default_preset_id(preset.host_id) == preset.id:
            self.store.set_default_preset(preset.host_id, "")
        self._sync_default_star()

    @staticmethod
    def _server_resource_overrun(resources: dict, preset: SubmitPreset) -> str:
        from .schedulers.base import parse_memory_mb

        if not isinstance(resources, dict):
            raise ValueError(
                "Cannot read the server CPU and memory budgets. Check the server connection."
            )
        cores, memory = resources.get("cpus"), resources.get("memory_mb")
        if type(cores) is not int or cores < 1 or type(memory) is not int or memory < 1:
            raise ValueError(
                "Cannot read the server CPU and memory budgets. Check the server connection."
            )
        wanted_memory = parse_memory_mb(preset.memory) if preset.memory else 512
        errors = []
        if preset.cpus_per_task > cores:
            errors.append(
                f"CPU request {preset.cpus_per_task} exceeds the server budget of {cores} cores."
            )
        if wanted_memory > memory:
            errors.append(
                f"Memory request {input_scan.format_memory(wanted_memory)} exceeds the server budget of {input_scan.format_memory(memory)}."
            )
        wanted_gpus = int(preset.gpus or 0)
        gpus = resources.get("gpus")
        gpus = gpus if type(gpus) is int and gpus >= 0 else 0
        if wanted_gpus > gpus:
            errors.append(f"GPU request {wanted_gpus} exceeds the server budget of {gpus} GPUs.")
        return "\n".join(errors) + (
            "\nAdjust the Resources fields and submit again." if errors else ""
        )

    def _submit_notice(self, message: str) -> None:
        self.lbl_submit_error.setText(message)
        self.lbl_submit_error.setVisible(bool(message))

    @staticmethod
    def _server_destination(host) -> tuple:
        return (
            host.id,
            host.backend,
            host.server_url,
            host.server_key_path,
            host.server_ca_file,
            host.server_id,
        )

    def _check_server_budget(self, host) -> None:
        from .server_backend import backend_for
        from .tasks import run_async

        snapshot = copy.deepcopy(host)
        destination = self._server_destination(snapshot)
        self._server_check_pending = True
        self.btn_submit.setEnabled(False)
        self._submit_notice("Checking server budget…")

        def done(resources):
            self._server_check_pending = False
            self.btn_submit.setEnabled(True)
            current = self.current_host()
            if not self.isVisible():
                return
            if current is None or self._server_destination(current) != destination:
                self._submit_notice("The host changed. Submit again to check its budget.")
                return
            self._submit(server_resources=resources, server_destination=destination)

        def failed(message):
            self._server_check_pending = False
            self.btn_submit.setEnabled(True)
            if self.isVisible():
                self._submit_notice("Cannot submit: " + message)

        run_async(
            self.service.pool,
            lambda: backend_for(snapshot).client.request("GET", "/system/resources"),
            on_success=done,
            on_error=failed,
            owner=self,
        )

    def _submit(self, *, server_resources=None, server_destination=None) -> None:
        if self._server_check_pending:
            return
        self._submit_notice("")
        if (
            self.chk_scan_resources.isChecked()
            and self.selected_files()
            and getattr(self, "_resource_scan_error", "")
        ):
            QMessageBox.warning(self, "Submit", self._resource_scan_error)
            return
        host = self.current_host()
        if host is None:
            QMessageBox.warning(
                self,
                "Submit",
                "Every host is disabled. Enable one in the Hosts dialog."
                if self.store.host_list()
                else "Add a host profile first.",
            )
            return
        if not host.enabled:
            # Disabled in the Hosts dialog while this window was open.
            QMessageBox.warning(
                self, "Submit", f"{host.name} is disabled. Enable it in the Hosts dialog."
            )
            return
        files = self.selected_files()
        missing = [path for path in files if not os.path.isfile(path)]
        if missing:
            QMessageBox.warning(self, "Submit", f"File not found:\n{missing[0]}")
            return
        try:
            for path in files:
                check_input_name(os.path.basename(path))
            check_input_name(self.remote_input())
        except ValueError as exc:
            QMessageBox.warning(self, "Submit", str(exc))
            return
        preset = self.collect_preset()
        if not preset.command_template.strip():
            QMessageBox.warning(self, "Submit", "Enter the command to run.")
            return
        overrun = self._resource_overrun(host, preset)
        if host.is_job_server:
            if server_destination != self._server_destination(host):
                self._check_server_budget(host)
                return
            try:
                overrun = self._server_resource_overrun(server_resources, preset)
            except ValueError as exc:
                overrun = str(exc)
        if overrun:
            self._submit_notice(overrun)
            return
        warning = (
            ""
            if host.is_job_server
            else get_scheduler(host.scheduler).request_warning(preset, host.submit_options)
        )
        if warning:
            answer = QMessageBox.question(self, "Submit", f"{warning}\n\nSubmit anyway?")
            if answer != QMessageBox.StandardButton.Yes:
                return
        remote_dir = self.remote_dir()
        if self.box_remote.isChecked() and not remote_dir:
            QMessageBox.warning(
                self, "Submit", "Enter the directory on the host, or untick the box."
            )
            return
        retired = retired_tags_message(preset.command_template)
        if retired:
            QMessageBox.warning(self, "Submit", retired)
            return
        if not files and not self.remote_input() and references_input(preset.command_template):
            # Would substitute to `orca  > .out` and fail on the host; caught
            # here rather than in tomorrow's log.
            QMessageBox.warning(
                self,
                "Submit",
                "The command uses {input}, but this job has no input file.\n\n"
                "Add one above, name one under “Work already on the host”, or "
                "write a command that does not refer to an input.",
            )
            return
        if not files and not remote_dir:
            # Not an error -- an input-less command is a real job -- but far
            # more often a forgotten file.
            confirm = QMessageBox.question(
                self,
                "Submit",
                "No input files, and no directory on the host.\n\n"
                "The command will run in a new, empty directory. Submit anyway?",
            )
            if confirm != QMessageBox.StandardButton.Yes:
                return
        batch = self._batch_active() and len(files) > 1
        numbered = numbered_file_tags(preset.command_template)
        available = 1 if batch else (len(files) or (1 if self.remote_input() else 0))
        if numbered and numbered[-1] > available:
            # Left as written, {3} would reach the host as a literal and the
            # program would be handed a file called "{3}".
            QMessageBox.warning(
                self,
                "Submit",
                f"The command uses {{{numbered[-1]}}}, but "
                + (
                    "each job in a batch has only its own file, {1}."
                    if batch
                    else f"the file list has {available} file(s)."
                ),
            )
            return
        try:
            if not batch:
                check_upload_names(files, windows=host.scheduler == SCHEDULER_WINDOWS)
        except ValueError as exc:
            QMessageBox.warning(self, "Submit", str(exc))
            return
        if batch and remote_dir:
            # Guarded in the UI already; asserted here too in case a caller
            # drives the model directly.
            QMessageBox.warning(
                self,
                "Submit",
                "Batch submission cannot be combined with a directory already on the host.",
            )
            return
        if not self._confirm_duplicate(files):
            return
        if not ensure_password(self.service, host, self):
            return
        # Checked before the batch branch: batch mode excludes the relay box
        # altogether, so an unticked tag would ship verbatim and only fail an
        # hour later on the cluster. Also the path Resubmit takes.
        if not self.box_relay.isChecked() and self._files_with_relay_tags(files):
            QMessageBox.warning(
                self,
                "Submit",
                "This input still contains a "
                f"{structure_relay.TAG_RE.pattern} tag, which only means "
                "something when a file is being reused from a previous job.\n\n"
                "Tick 'Reuse a file from a previous job' and choose that job, "
                "or edit the tag out of the input.",
            )
            return
        if batch:
            try:
                self._submit_batch(host, preset, files, server_resources=server_resources)
            except (ValueError, OSError) as exc:
                self._submit_notice(str(exc))
                return
            self.accept()
            return
        relay_source_dir = ""
        relay_filenames: List[str] = []
        relay_job: Optional[Job] = None
        upload_files: Optional[List[str]] = None
        if self.box_relay.isChecked():
            # Original paths are what the duplicate check just looked at; the
            # substituted copies are what actually get uploaded, so this runs last.
            relay_job = self.selected_relay_job()
            if relay_job is None:
                QMessageBox.warning(self, "Submit", "Choose a job to reuse a file from.")
                return
            if not relay_job.remote_dir:
                QMessageBox.warning(
                    self, "Submit", f"'{relay_job.name}' has no remote directory recorded."
                )
                return
            try:
                for path in files:
                    with open(path, "r", encoding="utf-8", errors="replace") as handle:
                        for filename in structure_relay.relay_plan(handle.read(), relay_job):
                            if filename not in relay_filenames:
                                relay_filenames.append(filename)
                # Uploaded instead of the originals, but the job still belongs
                # to the files the user picked, not to these scratch copies.
                # Only a file with a tag is rewritten: materialize() refuses
                # one with none, so a second input file (a basis set, a
                # restart) made the whole submission fail.
                tagged = set(self._files_with_relay_tags(files))
                if not tagged:
                    raise structure_relay.StructureRelayError(
                        f"No {structure_relay.TAG_RE.pattern} tag was found in the input, "
                        "so there is nothing to fill in."
                    )
                upload_files = [
                    structure_relay.materialize(path, relay_job) if path in tagged else path
                    for path in files
                ]
            except (structure_relay.StructureRelayError, OSError) as exc:
                QMessageBox.warning(self, "Submit", str(exc))
                return
            relay_source_dir = relay_job.remote_dir
        name = self.txt_job_name.text().strip() or self._default_job_name(files, remote_dir)
        after = self.chain_predecessor() if self.chain_requested() else None
        chain_any = self.chain_any_requested()
        if self.force_requested() and relay_job is not None and relay_job.is_active:
            QMessageBox.warning(
                self,
                "Submit",
                f"'{relay_job.name}' has not finished, and this job reuses a file from it, "
                "so it has to wait for it. Untick Force run, or wait until that job is done.",
            )
            return
        if relay_job is not None and relay_job.is_active and not self._waits_for(after, relay_job):
            # The copy runs first thing in the job script, so it must not
            # start before the relay source finishes, whichever job a chain
            # or a slot limit would otherwise put it behind.
            lane = (
                self._lane_of(host, relay_job) if after is not None and self.slot_limit() else None
            )
            if lane:
                # Joins the source's lane rather than the shortest one, which
                # keeps the slot limit.
                after = lane[-1]
                chain_any = chain_any and after is not relay_job
            elif after is None:
                # afterok, not afterany: a failed source leaves nothing worth copying.
                after = relay_job
                chain_any = False
            else:
                QMessageBox.warning(
                    self,
                    "Submit",
                    f"This job reuses a file from '{relay_job.name}', which has not finished, "
                    f"but it would run after '{after.name}', which does not wait for it.\n\n"
                    "Untick 'Run after the job already queued', or wait until that job is done.",
                )
                return
        try:
            self.service.submit(
                host,
                preset,
                name,
                files,
                after_job=after,
                start_after=self.selected_start_time(),
                chain_any=chain_any,
                relay_source_dir=relay_source_dir,
                relay_filenames=relay_filenames,
                remote_dir=remote_dir,
                remote_input=self.remote_input(),
                upload_files=upload_files,
                force_run=self.force_requested(),
                force_after_previous=self.force_wait_requested(),
                note=self.txt_note.text(),
                **self._download_choices(),
            )
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, "Submit", str(exc))
            return
        self._remember(host, preset)
        self.accept()

    def _waits_for(self, job: Optional[Job], predecessor: Job) -> bool:
        """True when ``job`` is ``predecessor`` or chained somewhere behind it."""
        seen = set()
        while job is not None and job.id not in seen:
            if job.id == predecessor.id:
                return True
            seen.add(job.id)
            job = self.store.jobs.get(job.after_job_id) if job.after_job_id else None
        return False

    def _lane_of(self, host: HostProfile, job: Job) -> Optional[List[Job]]:
        """The slot-limit lane ``job`` runs in, if it is in one."""
        for lane in self.store.chain_lanes(host.id):
            if any(member.id == job.id for member in lane):
                return lane
        return None

    def _submit_batch(
        self, host: HostProfile, preset: SubmitPreset, files: List[str], *, server_resources=None
    ) -> None:
        """Submit each file as its own job, named after itself.

        Chaining is resolved fresh per file: :meth:`chain_predecessor` reads
        the store, so a job this loop just added becomes the predecessor for
        the next one -- letting "batch" and "run one after another" compose
        with nothing special-cased here.
        """
        prepared = []
        rounded_up = []
        for path in files:
            individual = copy.deepcopy(preset)
            if self.chk_scan_resources.isChecked():
                found = input_scan.scan(path)
                if found.cores > 2**31 - 1:
                    raise ValueError(
                        f"{os.path.basename(path)}: CPU request is outside the supported range"
                    )
                if self._scan_may_replace_cpus(preset.cpus_per_task):
                    base = preset.ntasks if self._ntasks_by_hand else self._preset_ntasks
                    split = (base, max(1, self._preset_cpus))
                    if found.cores:
                        split = self._split_cores(host, found, base)
                        rounded = self._rounded_up(found, *split)
                        if rounded:
                            rounded_up.append(f"{os.path.basename(path)}: {rounded.strip()}")
                    individual.ntasks, individual.cpus_per_task = split
                if self._scan_may_replace_memory(preset.memory):
                    total = found.total_memory_mb(individual.ntasks * individual.cpus_per_task)
                    individual.memory = input_scan.format_memory(total) or self._preset_memory
            overrun = self._resource_overrun(host, individual)
            if host.is_job_server:
                overrun = self._server_resource_overrun(server_resources, individual)
            if overrun:
                raise ValueError(f"{os.path.basename(path)}: {overrun}")
            prepared.append((path, individual))
        for path, individual in prepared:
            name = os.path.splitext(os.path.basename(path))[0]
            after = self.chain_predecessor() if self.chain_requested() else None
            self.service.submit(
                host,
                individual,
                name,
                [path],
                after_job=after,
                start_after=self.selected_start_time(),
                chain_any=self.chain_any_requested(),
                force_run=self.force_requested(),
                force_after_previous=self.force_wait_requested(),
                note=self.txt_note.text(),
                **self._download_choices(),
            )
        # The form shows this for the first file only.
        for note in rounded_up:
            self.service.message.emit(note)
        self._remember(host, preset)

    def _remember(self, host: HostProfile, preset: SubmitPreset) -> None:
        """Open the next submission on this host, not whichever sorts first.

        The host, and which saved preset this was made with (if any), for
        Settings' "start from the preset last used". The fields themselves
        are not stored: restoring a previous submission's fields was tried
        and taken out.
        """
        self.store.set_pref("last_host_id", host.id)
        self.store.note_preset_used(host.id, self.cmb_preset.currentData() or "")

    def _download_choices(self) -> dict:
        """Where and what this job downloads, as chosen in this window."""
        downloads = self.chk_auto_download.isChecked()
        return {
            "download_all": downloads and self.chk_download_all.isChecked(),
            "beside_input": self.chk_beside_input.isChecked(),
            "download_root": self.txt_download_root.text().strip() or None,
        }

    def _confirm_duplicate(self, files: List[str]) -> bool:
        """Warn when this input has been submitted before. False cancels.

        Not for Resubmit, which is somebody asking for exactly that -- this
        catches the accidental double submission.
        """
        if not self.store.get_pref("warn_duplicate_submission", True):
            return True
        wanted = {os.path.abspath(path) for path in files if path}
        if not wanted:
            return True
        clashes = [
            job
            for job in self.store.job_list()
            if wanted & {os.path.abspath(p) for p in (job.input_files or []) if p}
        ]
        if not clashes:
            return True
        running = [job for job in clashes if job.is_active]
        # The running one when there is one: naming a finished job while
        # saying "is running" described the wrong job.
        first = running[0] if running else clashes[0]
        detail = (
            f"'{first.name}' is {first.state.lower()} on {first.host_name or 'a host'}"
            if running
            else f"'{first.name}' was submitted before ({first.state.lower()})"
        )
        if len(clashes) > 1:
            detail += f", and {len(clashes) - 1} more"
        answer = QMessageBox.question(
            self,
            "Already submitted",
            f"{os.path.basename(files[0])} has been submitted from here before.\n\n"
            f"{detail}.\n\nSubmit it again?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _default_job_name(self, files: List[str], remote_dir: str) -> str:
        """What the job is called when the user did not name it."""
        if files:
            return os.path.basename(files[0])
        if self.remote_input():
            return os.path.basename(self.remote_input())
        if remote_dir:
            return os.path.basename(remote_dir.rstrip("/\\")) or "job"
        return "job"
