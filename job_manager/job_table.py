"""Job monitor table presentation, sorting and filtering."""

from __future__ import annotations

import re
import time
from typing import List, Optional

from PySide6.QtCore import (
    QAbstractTableModel,
    QModelIndex,
    QObject,
    QSortFilterProxyModel,
    Qt,
)
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QHeaderView,
    QStyledItemDelegate,
    QWidget,
)

from .models import (
    STATE_BLOCKED,
    STATE_CANCELLED,
    STATE_COMPLETING,
    STATE_DONE,
    STATE_DOWNLOADING,
    STATE_FAILED,
    STATE_LOST,
    STATE_NEW,
    STATE_PENDING,
    STATE_HELD,
    STATE_QUEUED,
    STATE_SUBMITTED,
    STATE_UPLOADING,
    hold_reasons,
    STATE_RUNNING,
    Job,
    assign_job_numbers,
    queue_position,
)
from .service import JobService
from .theme import (
    CY_AMBER,
    CY_GREEN,
    CY_GREY,
    CY_PURPLE,
    CY_RED,
    CY_TEAL,
)

#: A queue id's leading number, past the helper queue's "job_" prefix.
_QUEUE_NUMBER = re.compile(r"(?:job_)?(\d+)(.*)\Z", re.DOTALL)

COLUMNS = (
    "No.",
    "Name",
    "Host",
    "Queue ID",
    "State",
    "After",
    "Elapsed",
    "Submitted",
    "Updated",
    "Priority",
    "Note",
)


_STATE_COLORS = {
    STATE_RUNNING: CY_GREEN,
    STATE_PENDING: CY_AMBER,
    STATE_DONE: CY_TEAL,
    STATE_FAILED: CY_RED,
    STATE_LOST: CY_PURPLE,
    STATE_HELD: CY_GREY,
    STATE_BLOCKED: CY_RED,
}


def format_duration(seconds: float) -> str:
    total = int(max(0, seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def format_stamp(stamp: float) -> str:
    if not stamp:
        return "-"
    try:
        return time.strftime("%m-%d %H:%M", time.localtime(stamp))
    except (OverflowError, OSError, ValueError):
        return "-"


class _DescendingFirstHeaderView(QHeaderView):
    """Starts a newly clicked sort column in descending order.

    Qt's QHeaderView always picks AscendingOrder when switching to a different
    column section. Recording the active sort section on press and flipping
    only on sectionClicked keeps header-resize drags and programmatic
    setSortIndicator() calls (such as restoring monitor_view_state) untouched.
    """

    def __init__(self, orientation: Qt.Orientation, parent: Optional[QWidget] = None) -> None:
        super().__init__(orientation, parent)
        self.setSectionsClickable(True)
        self._press_sort_section = -1
        self.sectionClicked.connect(self._on_section_clicked)

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt's spelling
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_sort_section = self.sortIndicatorSection()
        super().mousePressEvent(event)

    def _on_section_clicked(self, logical_index: int) -> None:
        if logical_index != self._press_sort_section:
            if self.sortIndicatorOrder() != Qt.SortOrder.DescendingOrder:
                self.setSortIndicator(logical_index, Qt.SortOrder.DescendingOrder)
        self._press_sort_section = self.sortIndicatorSection()


class _StateColorDelegate(QStyledItemDelegate):
    """Keeps the State column's colour when its row is selected.

    Qt paints selected text with HighlightedText and ignores the model's
    ForegroundRole while selected, so RUNNING/FAILED/etc. all rendered the
    same near-black. Overriding the palette colour, not the pen after the
    fact, is what actually takes effect in both states.
    """

    def initStyleOption(self, option, index) -> None:  # noqa: N802 - Qt's spelling
        super().initStyleOption(option, index)
        color = index.data(Qt.ItemDataRole.ForegroundRole)
        if color is not None:
            option.palette.setColor(option.palette.ColorRole.Text, color)
            option.palette.setColor(option.palette.ColorRole.HighlightedText, color)


class JobTableModel(QAbstractTableModel):
    """Read-only view of the store's job list."""

    def __init__(self, service: JobService, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.service = service
        self._rows: List[Job] = []
        #: When set, the table shows this fixed list instead of the live store.
        self._archived: Optional[List[Job]] = None
        self.reload()

    def show_archive(self, jobs: Optional[List[Job]]) -> None:
        """Display an archived list, or None to go back to the live store."""
        self._archived = jobs
        self.reload()

    def reload(self) -> None:
        self.beginResetModel()
        if self._archived is not None:
            self._rows = list(self._archived)
        else:
            self._rows = self.service.store.job_list()
        assign_job_numbers(self._rows)
        self._submitted_at = {job.id: job.submitted_at for job in self._rows}
        self.endResetModel()

    def display_state(self, job: Job) -> str:
        """What the State column says, which is not always ``job.state``.

        A chained job the queue calls PENDING is either still waiting its turn
        or waiting for something that already failed, and those two deserve
        very different reactions from the user.

        A Job Server job that only a free slot holds back is QUEUED, the
        server's own word for it; a dependency wait still surfaces through
        the hold reasons above, not here.
        """
        # The cached set, not chain_blocker: asked twice per row per repaint,
        # and chain_blocker walks the whole chain each time.
        if job.id in self.service.store.blocked_ids():
            return STATE_BLOCKED
        if hold_reasons(job, self.service.store.jobs):
            return STATE_HELD
        if job.state == STATE_PENDING and job.server_job_id:
            predecessor = self.predecessor_of(job)
            if predecessor is None or predecessor.is_terminal:
                return STATE_QUEUED
        return job.state

    def predecessor_of(self, job: Job) -> Optional[Job]:
        if not job.after_job_id:
            return None
        return self.service.store.jobs.get(job.after_job_id)

    def job_at(self, row: int) -> Optional[Job]:
        if 0 <= row < len(self._rows):
            return self._rows[row]
        return None

    def row_of(self, job_id: str) -> int:
        for index, job in enumerate(self._rows):
            if job.id == job_id:
                return index
        return -1

    def refresh_job(self, job_id: str) -> None:
        row = self.row_of(job_id)
        if row < 0 or self._submitted_at.get(job_id) != self._rows[row].submitted_at:
            self.reload()
            return
        self.dataChanged.emit(self.index(row, 0), self.index(row, len(COLUMNS) - 1))

    # --- Qt model interface -------------------------------------------------

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(COLUMNS)

    def headerData(self, section: int, orientation, role=Qt.ItemDataRole.DisplayRole):
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if orientation == Qt.Orientation.Horizontal and 0 <= section < len(COLUMNS):
            return COLUMNS[section]
        return None

    def data(self, index: QModelIndex, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        job = self.job_at(index.row())
        if job is None:
            return None

        if role == Qt.ItemDataRole.DisplayRole:
            column = COLUMNS[index.column()]
            if column == "No.":
                return job.number
            if column == "Name":
                return job.name
            if column == "Priority":
                return job.priority
            if column == "Note":
                # One line in the table; the whole note is the tooltip.
                lines = job.note.strip().splitlines()
                return lines[0] if lines else ""
            if column == "Host":
                return job.host_name
            if column == "Queue ID":
                return job.remote_job_id or "-"
            if column == "State":
                state = self.display_state(job)
                reasons = hold_reasons(job, self.service.store.jobs)
                suffix = " — " + " / ".join(reasons) if state == STATE_HELD and reasons else ""
                if state == STATE_FAILED and job.rc is not None:
                    suffix = f" (rc={job.rc})"
                elif (
                    state in (STATE_PENDING, STATE_QUEUED)
                    and job.state == STATE_PENDING
                    and job.server_queue_ahead >= 0
                ):
                    suffix = f" ({queue_position(job.server_queue_ahead)})"
                return f"{state}{suffix}"
            if column == "After":
                predecessor = self.predecessor_of(job)
                if predecessor is None:
                    return "-"
                return predecessor.name + ("" if job.chain_any else " (on success)")
            if column == "Elapsed":
                if job.is_terminal or job.state == STATE_RUNNING or job.started_at:
                    return format_duration(job.elapsed())
                return f"wait {format_duration(job.waiting())}"
            if column == "Submitted":
                return format_stamp(job.submitted_at)
            if column == "Updated":
                return format_stamp(job.updated_at)
        elif role == Qt.ItemDataRole.ToolTipRole and COLUMNS[index.column()] == "Note":
            return job.note.strip() or None
        elif role == Qt.ItemDataRole.UserRole:
            # The raw value behind the formatted text, so sorting is numeric
            # ("10m" vs "2m") rather than string order.
            column = COLUMNS[index.column()]
            if column == "Queue ID":
                queue_id = str(job.remote_job_id or "-")
                # PBS's 1234.server and the helper's job_10000_<id>.sh order by
                # their number too, not as text.
                match = _QUEUE_NUMBER.match(queue_id)
                if match:
                    return (0, int(match.group(1)), match.group(2).casefold())
                return (1, 0, queue_id.casefold())
            if column == "Elapsed":
                return (
                    job.elapsed()
                    if (job.is_terminal or job.state == STATE_RUNNING or job.started_at)
                    else job.waiting()
                )
            if column == "Submitted":
                return job.submitted_at
            if column == "Updated":
                return job.updated_at
            return self.data(index, Qt.ItemDataRole.DisplayRole)
        elif role == Qt.ItemDataRole.ForegroundRole and index.column() == COLUMNS.index("State"):
            color = _STATE_COLORS.get(self.display_state(job))
            if color:
                return QColor(color)
        elif role == Qt.ItemDataRole.ToolTipRole:
            lines = [f"Remote: {job.remote_dir or '-'}"]
            reasons = hold_reasons(job, self.service.store.jobs)
            if reasons:
                lines.insert(0, "Held: " + " / ".join(reasons))
            if job.local_dir:
                lines.append(f"Local: {job.local_dir}")
            if job.submitted_at:
                lines.append(f"Queue wait: {format_duration(job.waiting())}")
            if job.started_at or job.is_terminal:
                lines.append(f"Run time: {format_duration(job.elapsed())}")
            blocker = self.service.store.chain_blocker(job)
            if blocker is not None:
                lines.append(
                    f"Will never start: it waits for {blocker.name} to succeed, "
                    f"and that job {blocker.state.lower()}."
                )
            if job.last_error:
                lines.append(f"Error: {job.last_error}")
            return "\n".join(lines)
        return None


_RUNNING = frozenset({STATE_RUNNING, STATE_COMPLETING, STATE_DOWNLOADING})
_WAITING = frozenset(
    {
        STATE_NEW,
        STATE_UPLOADING,
        STATE_SUBMITTED,
        STATE_PENDING,
        STATE_HELD,
        STATE_QUEUED,
        STATE_BLOCKED,
    }
)

#: The state filter's choices, as the Job Server's dashboard offers them, and
#: the State-column values each one shows. None shows every job.
JOB_STATE_FILTERS = {
    "All jobs": None,
    "Running and waiting": _RUNNING | _WAITING,
    "Running": _RUNNING,
    "Waiting": _WAITING,
    "Finished": frozenset({STATE_DONE}),
    "Failed or cancelled": frozenset({STATE_FAILED, STATE_CANCELLED, STATE_LOST}),
}


class JobFilterProxyModel(QSortFilterProxyModel):
    """Sits between the table and :class:`JobTableModel`: click a header to
    sort, type to filter, without changing what the model itself holds.

    Sorting reads UserRole, not the formatted text ("10m" vs "2m 05s").
    Filtering matches any column, not only the job name.
    """

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._search = ""
        self._states: Optional[frozenset] = None
        self.setSortCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)

    def set_search_text(self, text: str) -> None:
        text = (text or "").strip().lower()
        if text == self._search:
            return
        self._search = text
        self.invalidateFilter()

    def set_state_filter(self, name: str) -> None:
        states = JOB_STATE_FILTERS.get(name)
        if states == self._states:
            return
        self._states = states
        self.invalidateFilter()

    def lessThan(self, left: QModelIndex, right: QModelIndex) -> bool:
        left_value = self.sourceModel().data(left, Qt.ItemDataRole.UserRole)
        right_value = self.sourceModel().data(right, Qt.ItemDataRole.UserRole)
        if left_value is None or right_value is None:
            return super().lessThan(left, right)
        if isinstance(left_value, str) and isinstance(right_value, str):
            if self.sortCaseSensitivity() == Qt.CaseSensitivity.CaseInsensitive:
                left_value, right_value = left_value.casefold(), right_value.casefold()
        if left_value == right_value and left.column() == COLUMNS.index("Submitted"):
            number_column = COLUMNS.index("No.")
            left_value = left.siblingAtColumn(number_column).data(Qt.ItemDataRole.UserRole)
            right_value = right.siblingAtColumn(number_column).data(Qt.ItemDataRole.UserRole)
        try:
            return left_value < right_value
        except TypeError:
            # A mismatched pair of values can happen
            # mid-reload; an approximate text order is no real loss.
            return str(left_value) < str(right_value)

    def filterAcceptsRow(self, source_row: int, source_parent: QModelIndex) -> bool:
        model = self.sourceModel()
        if self._states is not None:
            # What the State column says, so a chained job the queue calls
            # PENDING but that can never start is still found under Waiting
            # as BLOCKED rather than slipping between choices.
            job = model.job_at(source_row)
            if job is None or model.display_state(job) not in self._states:
                return False
        if not self._search:
            return True
        for column in range(model.columnCount()):
            value = model.index(source_row, column, source_parent).data(Qt.ItemDataRole.DisplayRole)
            if value and self._search in str(value).lower():
                return True
        return False
