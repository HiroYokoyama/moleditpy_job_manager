"""Choose where a job list's records are written: File > Write Job Records."""

from __future__ import annotations

import os

from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
)

from .theme import apply_theme


class WriteRecordsDialog(QDialog):
    """Three places a record can go; at least one must be chosen."""

    def __init__(self, count: int, selected: bool, start_dir: str = "", parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Write Job Records")
        apply_theme(self)
        layout = QVBoxLayout(self)
        scope = f"the {count} selected job(s)" if selected else f"all {count} job(s) in this list"
        intro = QLabel(
            f"Write a record of {scope} -- host, settings, notes and their history -- "
            "beside its files, so a job list can be rebuilt from the folders later.\n"
            "Records already there are extended, not replaced. The job list itself "
            "is not changed."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        self.chk_results = QCheckBox("Each job's results folder on this computer")
        self.chk_results.setChecked(True)
        layout.addWidget(self.chk_results)

        self.chk_hosts = QCheckBox("Each job's directory on its host (connects to each host)")
        self.chk_hosts.setToolTip(
            "A Job Server keeps its own record; only its results folder here is written."
        )
        layout.addWidget(self.chk_hosts)

        self.chk_other = QCheckBox("Another folder the results were moved to:")
        self.chk_other.setToolTip(
            "Each job is matched to its folder in there by the folder name it was "
            "downloaded into, or by the files it downloaded. A job that matches "
            "nothing gets its record in the chosen folder itself, under its own name."
        )
        layout.addWidget(self.chk_other)
        row = QHBoxLayout()
        self.txt_other = QLineEdit(start_dir)
        self.txt_other.setPlaceholderText("Folder")
        row.addWidget(self.txt_other, 1)
        browse = QPushButton("Browse...")
        browse.clicked.connect(self._browse)
        row.addWidget(browse)
        layout.addLayout(row)
        self.txt_other.textChanged.connect(lambda text: self.chk_other.setChecked(bool(text)))

        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Write")
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        for box in (self.chk_results, self.chk_hosts, self.chk_other):
            box.toggled.connect(self._sync)
        self.txt_other.textChanged.connect(self._sync)
        self._sync()

    def _browse(self) -> None:
        folder = QFileDialog.getExistingDirectory(
            self, "Folder the results were moved to", self.txt_other.text()
        )
        if folder:
            self.txt_other.setText(folder)

    def other_dir(self) -> str:
        text = self.txt_other.text().strip()
        return text if self.chk_other.isChecked() and text else ""

    def _sync(self) -> None:
        other_ok = not self.chk_other.isChecked() or os.path.isdir(self.txt_other.text().strip())
        chosen = (
            self.chk_results.isChecked() or self.chk_hosts.isChecked() or self.chk_other.isChecked()
        )
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(chosen and other_ok)
