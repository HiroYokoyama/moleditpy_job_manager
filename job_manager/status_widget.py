"""A permanent job counter in the main window's status bar.

The plugin used to have no presence in the application at all: unless the
monitor was open, a user had no way of knowing whether anything was running,
and after a restart nothing was even being polled. This widget is the standing
answer to "is the cluster still busy?", and creating it is also what starts
background tracking for jobs left over from a previous session.

The host app already puts its formula label in the status bar with
``addPermanentWidget``, so this needs no new API on the host side.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Optional

from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QLabel

from . import taskbar
from .presence import count_jobs, summary_text
from .theme import CY_GREEN, CY_GREY, CY_RED

if TYPE_CHECKING:
    from .service import JobService

#: Colours match the monitor's State column, so the two agree at a glance.
_BUSY_COLOR = CY_GREEN
_BLOCKED_COLOR = CY_RED
_IDLE_COLOR = CY_GREY

#: Shown with no active job, so the way into the monitor is always there.
_IDLE_TEXT = "none"


class JobStatusWidget(QLabel):
    """One line of text: how many jobs are running, waiting, or stuck."""

    def __init__(
        self, service: Optional[JobService] = None, on_click=None, parent=None, store=None
    ) -> None:
        super().__init__(parent)
        self.service: Optional[JobService] = None
        self._store = store
        self._on_click = on_click
        self._color = ""
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._connections = []
        if service is not None:
            self.attach(service)
        else:
            self.refresh()

    @property
    def store(self):
        """The service's store, or the one read at launch before there is one."""
        return self._store if self.service is None else self.service.store

    def attach(self, service: JobService) -> None:
        """Follow ``service``. In place: a click on this very widget builds it."""
        if self.service is not None:
            return
        self.service = service
        self._store = None
        # Named methods, not lambdas: a lambda slot keeps a strong reference to
        # this widget and can never be disconnected again, so a status bar
        # rebuilt by the host would leave the old one updating for ever.
        self._connections = [
            (service.jobs_changed, self.refresh),
            (service.job_updated, self._on_job_updated),
        ]
        for signal, slot in self._connections:
            signal.connect(slot)
        self.refresh()

    def _on_job_updated(self, _job_id: str = "") -> None:
        self.refresh()

    def counts(self) -> dict:
        """Running / waiting / blocked, counted off the live store."""
        return count_jobs(self.store)

    def summary(self, counts: Optional[dict] = None) -> str:
        """The text shown, or "" when there is nothing to report."""
        return summary_text(self.counts() if counts is None else counts)

    def refresh(self) -> None:
        # Counted once: this runs on every job update, and each pass walks the
        # whole job list asking the store about every chain.
        counts = self.counts()
        text = self.summary(counts)
        # The OS task bar / Dock badge carries the same count, so a minimised
        # MoleditPy still says the cluster is busy -- but only if asked. The
        # application icon belongs to the host, not to a plugin.
        if self.service is not None and self.store.get_pref("taskbar_badge", False):
            taskbar.set_badge(sum(counts.values()))
        # Hidden only when switched off in Settings; the badge above is its own
        # choice.
        shown = bool(self.store.get_pref("status_bar_counter", True))
        self.setVisible(shown)
        if not shown:
            self.setText("")
            self._color = ""
            return
        if not text:
            self._color = _IDLE_COLOR
        else:
            self._color = _BLOCKED_COLOR if counts["blocked"] else _BUSY_COLOR
        self.setText(f"Jobs: {text or _IDLE_TEXT}")
        # Do NOT call setStyleSheet here.  Once a widget has a stylesheet Qt
        # resolves its palette through it, so the colour never follows a later
        # theme switch.  QPalette override instead -- it respects change events.
        self._apply_color()
        blocked = counts["blocked"]
        self.setToolTip(
            f"{blocked} job(s) will never start: click to open the monitor."
            if blocked
            else "Job Manager: click to open the monitor."
        )

    def _apply_color(self) -> None:
        """Push the stored accent colour into the palette so it survives theme changes."""
        if not self._color:
            return
        from PySide6.QtGui import QColor, QPalette

        palette = self.palette()
        c = QColor(self._color)
        palette.setColor(QPalette.ColorRole.WindowText, c)
        palette.setColor(QPalette.ColorRole.Text, c)
        self.setPalette(palette)

    def changeEvent(self, event) -> None:  # noqa: N802 - Qt's spelling
        """Re-apply the accent colour when the application theme switches."""
        if event.type() == QEvent.Type.PaletteChange:
            self._apply_color()
        super().changeEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:
        """Same as a single click: a counter that opens on one is expected to
        open on two, and Qt sends press, release, then double-click."""
        if self._on_click is not None and event.button() == Qt.MouseButton.LeftButton:
            self._on_click()
        super().mouseDoubleClickEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if self._on_click is not None and event.button() == Qt.MouseButton.LeftButton:
            self._on_click()
        super().mouseReleaseEvent(event)

    def detach(self) -> None:
        """Undo every connection, clear the badge, and leave the status bar."""
        if self.service is not None:
            taskbar.clear_badge()
        for signal, slot in self._connections:
            try:
                signal.disconnect(slot)
            except TypeError:
                logging.debug("Job Manager: status widget already disconnected")
        self._connections = []
        parent = self.parent()
        if parent is not None and hasattr(parent, "removeWidget"):
            try:
                parent.removeWidget(self)
            except Exception:
                logging.debug("Job Manager: status widget not removed", exc_info=True)
        self.setParent(None)


def install(
    main_window, service: Optional[JobService] = None, on_click=None, store=None
) -> Optional[JobStatusWidget]:
    """Add the counter to ``main_window``'s status bar. None if there is none."""
    status_bar = main_window.statusBar() if hasattr(main_window, "statusBar") else None
    if status_bar is None:
        return None
    widget = JobStatusWidget(service, on_click=on_click, store=store)
    status_bar.addPermanentWidget(widget)
    return widget
