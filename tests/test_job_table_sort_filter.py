"""The job table can be sorted by clicking a header and filtered by typing.

Both go through a QSortFilterProxyModel sitting in front of the plain
JobTableModel, which is what keeps the model itself the simple, source-row-
indexed thing every other test already assumes.
"""

from __future__ import annotations

import unittest

import pytest

pytest.importorskip("PySide6.QtWidgets", reason="PySide6 is not installed")

from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from job_manager.jobs_dialog import COLUMNS, JobsDialog  # noqa: E402
from job_manager.models import (  # noqa: E402
    STATE_DONE,
    STATE_FAILED,
    STATE_PENDING,
    STATE_RUNNING,
    Job,
)

from .test_dialogs import DialogTestCase  # noqa: E402


class TestFilteringTheTable(DialogTestCase):
    def setUp(self):
        super().setUp()
        self.store.add_job(Job(id="a", name="benzene", host_name="alpha", submitted_at=1.0))
        self.store.add_job(Job(id="b", name="toluene", host_name="beta", submitted_at=2.0))
        self.store.add_job(Job(id="c", name="water", host_name="alpha", submitted_at=3.0))
        self.dialog = JobsDialog(self.service)
        self.addCleanup(self.dialog.deleteLater)

    def visible_names(self):
        return {
            self.dialog.proxy.index(row, COLUMNS.index("Name")).data()
            for row in range(self.dialog.proxy.rowCount())
        }

    def test_everything_is_visible_with_no_filter(self):
        self.assertEqual(self.visible_names(), {"benzene", "toluene", "water"})

    def test_filtering_by_name(self):
        self.dialog.txt_filter.setText("benz")
        self.assertEqual(self.visible_names(), {"benzene"})

    def test_filtering_by_host(self):
        self.dialog.txt_filter.setText("beta")
        self.assertEqual(self.visible_names(), {"toluene"})

    def test_filtering_is_case_insensitive(self):
        self.dialog.txt_filter.setText("BENZ")
        self.assertEqual(self.visible_names(), {"benzene"})

    def test_clearing_the_filter_shows_everything_again(self):
        self.dialog.txt_filter.setText("benz")
        self.dialog.txt_filter.setText("")
        self.assertEqual(self.visible_names(), {"benzene", "toluene", "water"})

    def test_no_match_shows_nothing(self):
        self.dialog.txt_filter.setText("xenon")
        self.assertEqual(self.visible_names(), set())

    def test_a_filtered_out_job_cannot_be_the_selection(self):
        self.dialog.table.selectRow(0)
        self.dialog.txt_filter.setText("xenon")
        self.assertIsNone(self.dialog.selected_job())


class TestFilteringByState(DialogTestCase):
    def setUp(self):
        super().setUp()
        for job_id, name, state in (
            ("a", "running", STATE_RUNNING),
            ("b", "waiting", STATE_PENDING),
            ("c", "done", STATE_DONE),
            ("d", "failed", STATE_FAILED),
        ):
            self.store.add_job(Job(id=job_id, name=name, host_name="myhost", state=state))
        self.dialog = JobsDialog(self.service)
        self.addCleanup(self.dialog.deleteLater)

    def visible_names(self):
        return {
            self.dialog.proxy.index(row, COLUMNS.index("Name")).data()
            for row in range(self.dialog.proxy.rowCount())
        }

    def choose(self, name):
        self.dialog.cmb_state_filter.setCurrentText(name)
        self.assertEqual(self.dialog.cmb_state_filter.currentText(), name)

    def test_all_jobs_is_the_default(self):
        self.assertEqual(self.dialog.cmb_state_filter.currentText(), "All jobs")
        self.assertEqual(self.visible_names(), {"running", "waiting", "done", "failed"})

    def test_each_choice_shows_its_states(self):
        expected = {
            "Running and waiting": {"running", "waiting"},
            "Running": {"running"},
            "Waiting": {"waiting"},
            "Finished": {"done"},
            "Failed or cancelled": {"failed"},
            "All jobs": {"running", "waiting", "done", "failed"},
        }
        for choice, names in expected.items():
            self.choose(choice)
            self.assertEqual(self.visible_names(), names, choice)

    def test_state_and_text_filters_combine(self):
        self.choose("Running and waiting")
        self.dialog.txt_filter.setText("wait")
        self.assertEqual(self.visible_names(), {"waiting"})

    def test_a_chained_job_that_can_never_start_counts_as_waiting(self):
        self.store.add_job(
            Job(id="e", name="chained", host_name="myhost", state=STATE_PENDING, after_job_id="d")
        )
        self.dialog.model.reload()
        self.assertEqual(self.dialog.model.display_state(self.store.jobs["e"]), "BLOCKED")
        self.choose("Waiting")
        self.assertEqual(self.visible_names(), {"waiting", "chained"})


class TestViewChoicesOutliveTheWindow(DialogTestCase):
    """Closing the Job Monitor is not quitting: the next window of the same
    session reopens on the same state filter and sort. A new process (a new
    service) starts from the defaults again."""

    def reopen(self, dialog):
        dialog.close()
        dialog.deleteLater()
        again = JobsDialog(self.service)
        self.addCleanup(again.deleteLater)
        return again

    def test_state_filter_and_sort_survive_a_reopen(self):
        self.store.add_job(Job(id="a", name="running", state=STATE_RUNNING))
        self.store.add_job(Job(id="b", name="done", state=STATE_DONE))
        first = JobsDialog(self.service)
        first.cmb_state_filter.setCurrentText("Running")
        first.table.horizontalHeader().setSortIndicator(
            COLUMNS.index("Name"), Qt.SortOrder.AscendingOrder
        )
        second = self.reopen(first)
        self.assertEqual(second.cmb_state_filter.currentText(), "Running")
        self.assertEqual(second.proxy.rowCount(), 1)
        self.assertEqual(second.proxy.sortColumn(), COLUMNS.index("Name"))
        self.assertEqual(second.proxy.sortOrder(), Qt.SortOrder.AscendingOrder)

    def test_esc_keeps_the_choice_too(self):
        first = JobsDialog(self.service)
        first.cmb_state_filter.setCurrentText("Finished")
        first.reject()
        second = self.reopen(first)
        self.assertEqual(second.cmb_state_filter.currentText(), "Finished")

    def test_a_new_session_starts_from_the_defaults(self):
        first = JobsDialog(self.service)
        first.cmb_state_filter.setCurrentText("Finished")
        first.close()
        first.deleteLater()
        self.service.monitor_view_state.clear()  # what a fresh process has
        second = JobsDialog(self.service)
        self.addCleanup(second.deleteLater)
        self.assertEqual(second.cmb_state_filter.currentText(), "All jobs")
        self.assertEqual(second.proxy.sortColumn(), COLUMNS.index("No."))

    def test_changes_are_recorded_immediately_and_json_serializable(self):
        import json

        dialog = JobsDialog(self.service)
        self.addCleanup(dialog.deleteLater)
        dialog.cmb_state_filter.setCurrentText("Waiting")
        dialog.table.horizontalHeader().setSortIndicator(
            COLUMNS.index("Host"), Qt.SortOrder.AscendingOrder
        )
        # Before the window even closes, a handoff sees the live choice.
        encoded = json.dumps(self.service.monitor_view_state)
        self.assertEqual(
            json.loads(encoded),
            {"state_filter": "Waiting", "sort_column": "Host", "sort_order": "ascending"},
        )

    def test_restore_tolerates_int_sort_column_and_ignores_invalid_values(self):
        self.service.monitor_view_state = {
            "state_filter": "Not a real filter",
            "sort_column": COLUMNS.index("Name"),
            "sort_order": Qt.SortOrder.AscendingOrder,
        }
        dialog = JobsDialog(self.service)
        self.addCleanup(dialog.deleteLater)
        self.assertEqual(dialog.cmb_state_filter.currentText(), "All jobs")
        self.assertEqual(dialog.proxy.sortColumn(), COLUMNS.index("Name"))
        self.assertEqual(dialog.proxy.sortOrder(), Qt.SortOrder.AscendingOrder)

        self.service.monitor_view_state = {"sort_column": "NoSuchColumn", "sort_order": "bogus"}
        second = JobsDialog(self.service)
        self.addCleanup(second.deleteLater)
        self.assertEqual(second.proxy.sortColumn(), COLUMNS.index("No."))
        self.assertEqual(second.proxy.sortOrder(), Qt.SortOrder.DescendingOrder)


class TestServerJobDisplayStates(DialogTestCase):
    """A Job Server job that only a free slot holds back is QUEUED, as the
    server calls it; a dependency wait stays a hold, with its reason."""

    def setUp(self):
        super().setUp()
        self.dialog = JobsDialog(self.service)
        self.addCleanup(self.dialog.deleteLater)

    def display(self, job_id):
        self.dialog.model.reload()
        return self.dialog.model.display_state(self.store.jobs[job_id])

    def test_a_server_job_waiting_for_a_slot_is_queued(self):
        self.store.add_job(Job(id="a", name="plain", state=STATE_PENDING, server_job_id="srv-1"))
        self.assertEqual(self.display("a"), "QUEUED")

    def test_a_server_job_waiting_for_its_predecessor_is_held(self):
        self.store.add_job(Job(id="p", name="first", state=STATE_RUNNING, server_job_id="srv-0"))
        self.store.add_job(
            Job(
                id="b", name="chained", state=STATE_PENDING, server_job_id="srv-2", after_job_id="p"
            )
        )
        self.assertEqual(self.display("b"), "HELD")

    def test_a_server_job_whose_predecessor_finished_is_queued(self):
        self.store.add_job(Job(id="p", name="first", state=STATE_DONE, server_job_id="srv-0"))
        self.store.add_job(
            Job(
                id="b", name="chained", state=STATE_PENDING, server_job_id="srv-2", after_job_id="p"
            )
        )
        self.assertEqual(self.display("b"), "QUEUED")

    def test_a_local_pending_job_stays_pending(self):
        self.store.add_job(Job(id="a", name="local", state=STATE_PENDING))
        self.assertEqual(self.display("a"), "PENDING")


class TestSortingTheTable(DialogTestCase):
    def setUp(self):
        super().setUp()
        self.a = Job(id="a", name="aaa", host_name="h", submitted_at=1.0, updated_at=100.0)
        self.b = Job(id="b", name="ccc", host_name="h", submitted_at=2.0, updated_at=300.0)
        self.c = Job(id="c", name="bbb", host_name="h", submitted_at=3.0, updated_at=200.0)
        for job in (self.a, self.b, self.c):
            self.store.add_job(job)
        self.dialog = JobsDialog(self.service)
        self.addCleanup(self.dialog.deleteLater)

    def names_in_order(self):
        return [
            self.dialog.proxy.index(row, COLUMNS.index("Name")).data()
            for row in range(self.dialog.proxy.rowCount())
        ]

    def test_ascending_by_name(self):
        self.dialog.proxy.sort(COLUMNS.index("Name"), Qt.SortOrder.AscendingOrder)
        self.assertEqual(self.names_in_order(), ["aaa", "bbb", "ccc"])

    def test_descending_by_name(self):
        self.dialog.proxy.sort(COLUMNS.index("Name"), Qt.SortOrder.DescendingOrder)
        self.assertEqual(self.names_in_order(), ["ccc", "bbb", "aaa"])

    def test_sorting_by_updated_uses_the_real_timestamp_not_its_text(self):
        column = COLUMNS.index("Updated")
        self.dialog.proxy.sort(column, Qt.SortOrder.AscendingOrder)
        # a=100, c=200, b=300 -- chronological, not the alphabetical order the
        # formatted "MM-DD HH:MM" strings would happen to fall in here.
        self.assertEqual(self.names_in_order(), ["aaa", "bbb", "ccc"])

    def test_sorting_by_elapsed_uses_seconds_not_the_formatted_text(self):
        long_running = Job(
            id="d",
            name="longrun",
            host_name="h",
            state=STATE_RUNNING,
            started_at=0.0,
            submitted_at=0.0,
            updated_at=0.0,
        )
        short_running = Job(
            id="e",
            name="shortrun",
            host_name="h",
            state=STATE_RUNNING,
            started_at=1_000_000_000.0,
            submitted_at=1_000_000_000.0,
            updated_at=1_000_000_000.0,
        )
        import time

        long_running.started_at = time.time() - 700  # "11m 40s"
        short_running.started_at = time.time() - 65  # "1m 05s"
        self.store.add_job(long_running)
        self.store.add_job(short_running)
        self.dialog.model.reload()

        column = COLUMNS.index("Elapsed")
        self.dialog.proxy.sort(column, Qt.SortOrder.AscendingOrder)
        names = self.names_in_order()
        # "1m 05s" sorts before "11m 40s" as text; by real seconds it is the
        # other way around, which is what this proves.
        self.assertLess(names.index("shortrun"), names.index("longrun"))

    def test_sorting_by_submitted_uses_the_real_timestamp(self):
        self.dialog.proxy.sort(COLUMNS.index("Submitted"), Qt.SortOrder.AscendingOrder)
        self.assertEqual(self.names_in_order(), ["aaa", "ccc", "bbb"])

    def test_default_sort_is_most_recently_submitted_first(self):
        # c=3, b=2, a=1 by submission; by update it would be b, c, a.
        self.assertEqual(self.names_in_order(), ["bbb", "ccc", "aaa"])
        self.assertEqual(self.dialog.proxy.sortColumn(), COLUMNS.index("No."))

    def numbers_in_order(self):
        return [
            self.dialog.proxy.index(row, COLUMNS.index("No.")).data()
            for row in range(self.dialog.proxy.rowCount())
        ]

    def test_numbers_follow_submission_order_and_survive_filtering(self):
        self.assertEqual(self.numbers_in_order(), [3, 2, 1])
        self.dialog.proxy.sort(COLUMNS.index("Name"), Qt.SortOrder.AscendingOrder)
        self.assertEqual(self.numbers_in_order(), [1, 3, 2])
        self.dialog.txt_filter.setText("bbb")
        self.assertEqual(self.numbers_in_order(), [3])

    def test_number_sort_is_numeric_beyond_nine_and_matches_submitted(self):
        for number in range(4, 13):
            self.store.add_job(Job(id=f"j{number}", submitted_at=float(number)))
        self.dialog.model.reload()
        for order in (Qt.SortOrder.AscendingOrder, Qt.SortOrder.DescendingOrder):
            self.dialog.proxy.sort(COLUMNS.index("No."), order)
            numbers = self.numbers_in_order()
            self.assertEqual(
                numbers, sorted(numbers, reverse=order == Qt.SortOrder.DescendingOrder)
            )
            self.dialog.proxy.sort(COLUMNS.index("Submitted"), order)
            self.assertEqual(self.numbers_in_order(), numbers)

    def test_numbers_refresh_when_submission_time_changes(self):
        self.a.submitted_at = 4.0
        self.dialog.model.refresh_job(self.a.id)
        self.assertEqual(self.names_in_order(), ["aaa", "bbb", "ccc"])
        self.assertEqual(self.numbers_in_order(), [3, 2, 1])

    def test_archive_numbers_use_its_submission_times_with_deterministic_ties(self):
        archived = [
            Job(id="z", submitted_at=9),
            Job(id="a", submitted_at=2),
            Job(id="b", submitted_at=2),
        ]
        self.dialog.model.show_archive(archived)
        self.assertEqual(self.numbers_in_order(), [3, 2, 1])
        self.dialog.proxy.sort(COLUMNS.index("Submitted"), Qt.SortOrder.DescendingOrder)
        self.assertEqual(self.numbers_in_order(), [3, 2, 1])
        self.dialog.model.show_archive(None)
        self.assertEqual(self.numbers_in_order(), [3, 2, 1])

    def test_text_sort_is_case_insensitive(self):
        self.a.name, self.b.name, self.c.name = "apple", "Zoo", "Banana"
        self.dialog.model.reload()
        self.dialog.proxy.sort(COLUMNS.index("Name"), Qt.SortOrder.AscendingOrder)
        self.assertEqual(self.names_in_order(), ["apple", "Banana", "Zoo"])

    def test_queue_ids_sort_numerically_and_allow_scheduler_suffixes(self):
        self.a.remote_job_id, self.b.remote_job_id, self.c.remote_job_id = "100", "20", "10.server"
        self.dialog.model.reload()
        self.dialog.proxy.sort(COLUMNS.index("Queue ID"), Qt.SortOrder.AscendingOrder)
        # 10.server, 20, 100: the suffix does not make a PBS id sort as text.
        self.assertEqual(self.names_in_order(), ["bbb", "ccc", "aaa"])

    def _click_header(self, column_name: str) -> None:
        header = self.dialog.table.horizontalHeader()
        section = COLUMNS.index(column_name)
        x = header.sectionViewportPosition(section) + header.sectionSize(section) // 2
        y = header.height() // 2
        QTest.mouseClick(
            header.viewport(),
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
            QPoint(x, y),
        )
        QApplication.processEvents()

    def test_clicking_another_column_header_starts_descending_then_toggles(self):
        self.dialog.resize(900, 400)
        self.dialog.show()
        QApplication.processEvents()

        # Default is No. descending; clicking Name starts descending too.
        self._click_header("Name")
        self.assertEqual(self.dialog.proxy.sortColumn(), COLUMNS.index("Name"))
        self.assertEqual(self.dialog.proxy.sortOrder(), Qt.SortOrder.DescendingOrder)
        self.assertEqual(self.names_in_order(), ["ccc", "bbb", "aaa"])
        self.assertEqual(self.service.monitor_view_state["sort_column"], "Name")
        self.assertEqual(self.service.monitor_view_state["sort_order"], "descending")

        # Clicking Name again toggles to ascending.
        self._click_header("Name")
        self.assertEqual(self.dialog.proxy.sortOrder(), Qt.SortOrder.AscendingOrder)
        self.assertEqual(self.names_in_order(), ["aaa", "bbb", "ccc"])
        self.assertEqual(self.service.monitor_view_state["sort_order"], "ascending")

        # Switching to another column (or back to No.) starts descending again.
        self._click_header("No.")
        self.assertEqual(self.dialog.proxy.sortColumn(), COLUMNS.index("No."))
        self.assertEqual(self.dialog.proxy.sortOrder(), Qt.SortOrder.DescendingOrder)
        self.assertEqual(self.numbers_in_order(), [3, 2, 1])

        # Clicking the already-active No. column toggles to ascending.
        self._click_header("No.")
        self.assertEqual(self.dialog.proxy.sortOrder(), Qt.SortOrder.AscendingOrder)
        self.assertEqual(self.numbers_in_order(), [1, 2, 3])


if __name__ == "__main__":
    unittest.main()
