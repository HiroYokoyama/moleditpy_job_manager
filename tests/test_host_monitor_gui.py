"""The live host panel: what it draws, what it asks, and when it stops.

The costly part of this feature is that it contacts hosts on a timer, so most
of what matters is about *not* doing that: not while the window is closed, not
twice over for a host that has not answered yet, and not with a fresh
connection every couple of seconds.
"""

from __future__ import annotations

import unittest
import unittest.mock

import pytest

pytest.importorskip("PySide6.QtWidgets", reason="PySide6 is not installed")

from PySide6.QtCore import Qt  # noqa: E402
from job_manager.jobs_dialog import JobsDialog  # noqa: E402
from job_manager.models import SCHEDULER_WINDOWS, Job  # noqa: E402
from job_manager.transport.base import CommandResult  # noqa: E402

from .fakes import make_host  # noqa: E402
from .test_dialogs import DialogTestCase  # noqa: E402

SAMPLE = "cores=8\nload=1.60 1.20 0.90\nmem_total=64000\nmem_free=16000\n"


class CountingTransport:
    """Answers the probe, and counts how often it was used and closed."""

    def __init__(self, output: str = SAMPLE, fail: str = "") -> None:
        self.output = output
        self.fail = fail
        self.runs = 0
        self.closes = 0
        self.commands: list = []

    def run(self, command, timeout=None):
        self.runs += 1
        self.commands.append(command)
        if self.fail:
            raise RuntimeError(self.fail)

        return CommandResult(0, self.output, "")

    def close(self):
        self.closes += 1


class HostMonitorTestCase(DialogTestCase):
    def setUp(self):
        super().setUp()
        self.transports = {}
        self.service.transport_for = self._transport_for

    def _transport_for(self, host):
        return self.transports.setdefault(host.id, CountingTransport())

    def web(self):
        from job_manager import web_service

        web = web_service.for_service(self.service, create=False)
        if web is None:
            web = web_service.for_service(self.service)
            self.addCleanup(web_service.shutdown_for, self.service)
        return web

    def monitor(self):
        from job_manager.host_monitor import HostMonitorDialog

        dialog = HostMonitorDialog(self.service, None)
        self.addCleanup(dialog.deleteLater)
        return dialog


class TestWhatItShows(HostMonitorTestCase):
    def test_job_server_is_sampled_through_its_api_and_can_be_hidden(self):
        # Stored False, as the Hosts dialog saves every Job Server host.
        server = make_host(id="job-server", backend="job_server", monitor_usage=False)
        self.store.add_host(server)
        requests = []

        class Client:
            def request(self, method, path):
                requests.append((method, path))
                return {
                    "cpu_percent": 25.0,
                    "memory_used_mb": 4096,
                    "memory_total_mb": 16384,
                    "running": 2,
                    "pending": 3,
                    "paused": False,
                    "cpus": 8,
                    "reserved_cpus": 6,
                    "gpus": 2,
                    "reserved_gpus": 1,
                    "gpu_usage": [
                        {"utilization_percent": 50, "memory_used_mb": 1, "memory_total_mb": 8}
                    ],
                }

        backend = unittest.mock.Mock(client=Client())
        with unittest.mock.patch("job_manager.server_backend.backend_for", return_value=backend):
            dialog = self.monitor()
            self.assertIn(server.id, [host.id for host in dialog.sampler.hosts()])
        # Never a shell command: a Job Server has none to offer.
        self.assertNotIn(server.id, self.transports)
        self.assertEqual(requests[0], ("GET", "/system/resources"))
        card = dialog.cards[server.id]
        self.assertIn("2 running, 3 waiting", card.lbl_load_avg.text())
        self.assertIn("6/8 CPUs reserved", card.lbl_load_avg.text())
        self.assertIn("1/2 GPUs", card.lbl_load_avg.text())
        self.assertTrue(card.meter_gpu.isVisibleTo(card))
        self.assertEqual(card.lbl_state.text(), "Job Server")
        self.assertIn("3 waiting", card.toolTip())

        dialog.set_visible_hosts([self.host.id])
        self.assertNotIn(server.id, dialog.cards)
        self.assertEqual(self.store.get_pref("host_monitor_hidden_hosts"), [server.id])

    def test_job_server_that_cannot_sign_in_says_why(self):
        server = make_host(id="job-server", backend="job_server")
        self.store.add_host(server)

        class Client:
            def request(self, method, path):
                raise ValueError(
                    "Sign in and register this device first: credential file is missing"
                )

        backend = unittest.mock.Mock(client=Client())
        with unittest.mock.patch("job_manager.server_backend.backend_for", return_value=backend):
            dialog = self.monitor()
        self.assertIn("Sign in and register this device", dialog.cards[server.id].lbl_state.text())

    def test_host_visibility_is_remembered_and_new_hosts_are_visible(self):
        dialog = self.monitor()
        dialog.set_visible_hosts([])
        self.assertEqual(dialog.cards, {})
        self.assertIn("Choose Hosts", dialog._empty_label.text())
        self.store.add_host(make_host(id="new-host", name="new workstation"))
        reopened = self.monitor()
        self.assertNotIn(self.host.id, reopened.cards)
        self.assertIn("new-host", reopened.cards)

    def test_service_shutdown_stops_sampling_with_a_monitor_still_open(self):
        dialog = self.monitor()
        transport = self.transports[self.host.id]
        self.assertTrue(dialog.sampler.active)
        self.assertTrue(dialog.sampler._timer.isActive())

        self.service.shutdown()

        self.assertFalse(dialog.sampler.active)
        self.assertFalse(dialog.sampler._timer.isActive())
        self.assertEqual(transport.closes, 1)
        self.assertEqual(dialog.sampler._transports, {})

    def test_service_shutdown_does_not_discard_queued_connection_cleanup(self):
        class DrainingPool:
            def __init__(self):
                self.tasks = []

            def start(self, task):
                self.tasks.append(task)

            def clear(self):
                self.tasks.clear()

            def waitForDone(self, timeout=-1):
                for task in self.tasks:
                    task.run_sync()
                self.tasks.clear()

        self.monitor()
        transport = self.transports[self.host.id]
        self.service.pool = DrainingPool()

        self.service.shutdown()

        self.assertEqual(transport.closes, 1)

    def test_a_card_for_every_host(self):
        self.store.add_host(make_host(id="second", name="workstation"))
        dialog = self.monitor()
        self.assertEqual(len(dialog.cards), 2)

    def test_all_running_jobs_refresh_without_sampling_the_host_again(self):
        for i in range(3):
            self.store.add_job(
                Job(
                    id=f"j{i}",
                    name=f"job{i}",
                    host_id=self.host.id,
                    state="RUNNING",
                    submitted_at=float(i),
                )
            )
        dialog = self.monitor()
        card = dialog.cards[self.host.id]
        probes = self.transports[self.host.id].runs
        self.assertEqual(len(card._running_job_labels), 2)
        self.assertEqual(card.lbl_job._head, "job2")
        self.store.jobs["j0"].state = "DONE"
        dialog._refresh_card_jobs()
        self.assertEqual(len(card._running_job_labels), 1)
        self.assertEqual(self.transports[self.host.id].runs, probes)

    def test_the_first_sample_arrives_without_waiting_for_the_timer(self):
        # Opening the window and looking at an empty card for two seconds is a
        # worse first impression than one command's delay.
        dialog = self.monitor()
        card = dialog.cards[self.host.id]
        self.assertEqual(card.meter_load.detail, "20%")
        self.assertIn("1.60 of 8 threads", card.meter_load.toolTip())
        self.assertAlmostEqual(card.meter_load.fraction, 0.2)

    def test_gpu_meter_appears_only_on_a_host_with_a_gpu(self):
        dialog = self.monitor()
        card = dialog.cards[self.host.id]
        self.assertFalse(card.meter_gpu.isVisibleTo(card))
        from job_manager import host_stats

        card.show_stats(host_stats.parse(SAMPLE + "gpu=0,60,2048,8192\ngpu=1,20,0,8192\n"))
        self.assertTrue(card.meter_gpu.isVisibleTo(card))
        self.assertEqual(card.meter_gpu.detail, "40%")
        self.assertIn("GPU 1: 20%", card.meter_gpu.toolTip())
        card.set_expanded(True)
        self.assertFalse(card.meter_gpu.isVisibleTo(card))
        self.assertTrue(card.graph_gpu.isVisibleTo(card))
        card.set_expanded(False)
        card.show_stats(host_stats.parse(SAMPLE))
        self.assertFalse(card.meter_gpu.isVisibleTo(card))

    def test_the_gpu_setting_hides_the_display_and_is_remembered(self):
        from job_manager import host_stats

        dialog = self.monitor()
        card = dialog.cards[self.host.id]
        card.show_stats(host_stats.parse(SAMPLE + "gpu=0,60,2048,8192\n"))
        self.assertTrue(dialog.action_gpus.isChecked())
        dialog.action_gpus.trigger()
        self.assertFalse(card.meter_gpu.isVisibleTo(card))
        self.assertIs(self.store.get_pref("host_monitor_gpus"), False)
        # Display only: the reading is still taken.
        card.show_stats(host_stats.parse(SAMPLE + "gpu=0,10,2048,8192\n"))
        self.assertFalse(card.meter_gpu.isVisibleTo(card))
        self.assertEqual(card.meter_gpu.detail, "10%")
        dialog.action_gpus.trigger()
        self.assertTrue(card.meter_gpu.isVisibleTo(card))
        dialog.action_gpus.trigger()
        self.assertFalse(self.monitor().action_gpus.isChecked())

    def test_the_bars_are_what_is_shown_by_default(self):
        # The question people open this for is "is there room on that
        # machine?", which a bar answers from across the room.
        dialog = self.monitor()
        card = dialog.cards[self.host.id]
        self.assertTrue(card.meter_load.isVisibleTo(card))
        self.assertFalse(card.graph_load.isVisibleTo(card))
        self.assertFalse(card.expanded)

    def test_a_card_is_never_squeezed_below_the_height_it_asked_for(self):
        # The scroll area shrinks what it holds down to its minimum before it
        # will show a scrollbar, so a window one row too short used to squash
        # the bars into a band barely taller than the caption under them.
        dialog = self.monitor()
        card = dialog.cards[self.host.id]
        self.assertGreaterEqual(card.minimumSizeHint().height(), card.sizeHint().height())

    def test_a_card_still_narrows(self):
        # Height only: the labels elide, and forcing a minimum width would put
        # a horizontal scrollbar under a narrow window.
        dialog = self.monitor()
        card = dialog.cards[self.host.id]
        self.assertLess(card.minimumSizeHint().width(), dialog.CARD_WIDTH)

    def test_the_card_grows_without_stretching_the_bars(self):
        dialog = self.monitor()
        card = dialog.cards[self.host.id]
        card.resize(400, card.sizeHint().height())
        card.layout().activate()
        meter_height = card.meter_cpu.height()
        job_top = card.lbl_job.y()
        tall = card.height() + 120
        card.resize(card.width(), tall)
        card.layout().activate()
        self.assertEqual(card.height(), tall)
        self.assertEqual(card.meter_cpu.height(), meter_height)
        self.assertEqual(card.lbl_job.y(), job_top)

    def test_history_graphs_keep_their_height_when_the_card_grows(self):
        dialog = self.monitor()
        card = dialog.cards[self.host.id]
        card.set_expanded(True)
        card.resize(400, card.sizeHint().height())
        card.layout().activate()
        heights = (card.graph_cpu.height(), card.graph_memory.height())
        card.resize(card.width(), card.height() + 180)
        card.layout().activate()
        self.assertEqual((card.graph_cpu.height(), card.graph_memory.height()), heights)
        self.assertTrue(card.meter_cpu.isHidden())
        card.set_expanded(False)
        self.assertTrue(card.graph_cpu.isHidden())
        self.assertFalse(card.meter_cpu.isHidden())

    def test_first_and_later_job_rows_have_the_same_spacing(self):
        from PySide6.QtWidgets import QApplication

        for index in range(4):
            self.store.add_job(
                Job(
                    id=f"row{index}",
                    host_id=self.host.id,
                    name=f"Calculation {index}",
                    state="RUNNING",
                )
            )
        dialog = self.monitor()
        dialog.show()
        QApplication.processEvents()
        card = dialog.cards[self.host.id]
        labels = [card.lbl_job, *card._running_job_labels]
        tops = [label.mapTo(card, label.rect().topLeft()).y() for label in labels]
        pitches = [second - first for first, second in zip(tops, tops[1:])]
        self.assertEqual(len(labels), 4)
        self.assertEqual(len(set(pitches)), 1, pitches)

    def test_the_history_button_opens_every_card_at_once(self):
        self.store.add_host(make_host(id="second", name="workstation"))
        dialog = self.monitor()

        dialog.action_history.setChecked(True)

        for card in dialog.cards.values():
            self.assertTrue(card.expanded, card.host.name)

    def test_pressing_it_again_closes_them(self):
        dialog = self.monitor()
        dialog.action_history.setChecked(True)
        dialog.action_history.setChecked(False)
        self.assertFalse(dialog.cards[self.host.id].expanded)

    def test_the_history_choice_is_remembered(self):
        dialog = self.monitor()
        dialog.action_history.setChecked(True)

        self.assertTrue(self.store.get_pref("host_monitor_history", False))
        again = self.monitor()
        self.assertTrue(again.action_history.isChecked())
        self.assertTrue(again.cards[self.host.id].expanded)

    def test_the_history_is_collected_even_while_it_is_hidden(self):
        # Expanding a card must not start the graph from nothing.
        dialog = self.monitor()
        card = dialog.cards[self.host.id]
        dialog._sample_all()
        dialog._sample_all()
        self.assertGreaterEqual(len(card.graph_load.values), 3)

    def test_memory_the_host_cannot_report_is_not_drawn_as_zero(self):
        self.transports[self.host.id] = CountingTransport(output="cores=4\nmem_total=16000\n")
        dialog = self.monitor()
        card = dialog.cards[self.host.id]
        self.assertIn("usage not reported", card.meter_memory.toolTip())
        self.assertEqual(card.meter_memory.fraction, 0.0)

    def test_the_bar_and_its_graph_share_a_colour(self):
        # Load green, memory blue, in both places: the pair read as one
        # reading rather than as two unrelated ones.
        from job_manager.host_monitor import GRAPH_LOAD, GRAPH_MEMORY

        dialog = self.monitor()
        card = dialog.cards[self.host.id]
        self.assertEqual(card.meter_load.color.name(), GRAPH_LOAD.name())
        self.assertEqual(card.graph_load.color.name(), GRAPH_LOAD.name())
        self.assertEqual(card.meter_memory.color.name(), GRAPH_MEMORY.name())
        self.assertEqual(card.graph_memory.color.name(), GRAPH_MEMORY.name())

    def test_the_graph_grows_a_point_per_sample(self):
        dialog = self.monitor()
        card = dialog.cards[self.host.id]
        before = len(card.graph_load.values)

        dialog._sample_all()
        dialog._sample_all()

        self.assertEqual(len(card.graph_load.values), before + 2)

    def test_the_graph_keeps_a_bounded_history(self):
        from job_manager.host_monitor import HISTORY

        dialog = self.monitor()
        card = dialog.cards[self.host.id]
        for _ in range(HISTORY + 20):
            dialog._sample_all()
        self.assertEqual(len(card.graph_load.values), HISTORY)

    def test_an_unreachable_host_says_so_and_keeps_the_others(self):
        self.store.add_host(make_host(id="second", name="down"))
        self.transports["second"] = CountingTransport(fail="ssh: connect: timed out")
        dialog = self.monitor()

        self.assertIn("timed out", dialog.cards["second"].lbl_state.text())
        self.assertEqual(dialog.cards[self.host.id].meter_load.detail, "20%")

    def test_a_windows_host_is_asked_in_powershell(self):
        self.store.hosts.clear()
        self.store.add_host(make_host(id="win", name="windows box", scheduler=SCHEDULER_WINDOWS))
        self.monitor()
        self.assertIn("Get-CimInstance", self.transports["win"].commands[0])


class TestWhatItCosts(HostMonitorTestCase):
    def test_one_connection_is_reused_across_samples(self):
        # At a two-second cadence, reconnecting each time would cost more than
        # the measurement.
        dialog = self.monitor()
        for _ in range(5):
            dialog._sample_all()
        transport = self.transports[self.host.id]
        self.assertGreaterEqual(transport.runs, 6)
        self.assertEqual(transport.closes, 0)

    def test_closing_stops_the_timer_and_hands_the_connection_back(self):
        dialog = self.monitor()

        dialog.reject()

        self.assertFalse(dialog.sampler._timer.isActive())
        self.assertEqual(self.transports[self.host.id].closes, 1)

    def test_a_host_still_answering_is_not_asked_again(self):
        # A host slower than the interval would otherwise get one worker per
        # tick until the pool is full of them, making it slower still.
        dialog = self.monitor()
        transport = self.transports[self.host.id]
        before = transport.runs
        dialog.sampler._busy.add(self.host.id)

        dialog._sample_all()

        self.assertEqual(transport.runs, before)

    def test_a_failed_probe_drops_the_connection(self):
        # The next tick builds a new one rather than reusing a socket the far
        # end has already closed.
        self.transports[self.host.id] = CountingTransport(fail="broken pipe")
        self.monitor()
        self.assertEqual(self.transports[self.host.id].closes, 1)

    def test_closing_does_not_block_the_caller_on_the_network(self):
        # transport.close() (paramiko especially) can block sending a
        # disconnect over a stalled socket. Closing the window queued it onto
        # the pool instead of calling it inline, so a pool that never runs its
        # queued work must still return from reject()/closeEvent() immediately,
        # with the transport already forgotten either way.
        class QueueOnlyPool:
            def __init__(self):
                self.queued = []

            def start(self, task):
                self.queued.append(task)

            def clear(self):
                pass

            def waitForDone(self, msecs=-1):
                pass

        dialog = self.monitor()
        pool = QueueOnlyPool()
        dialog.service.pool = pool
        transport = self.transports[self.host.id]

        dialog.reject()

        self.assertEqual(transport.closes, 0)  # not run inline
        self.assertEqual(len(pool.queued), 1)  # queued for the pool instead
        self.assertEqual(dialog.sampler._transports, {})  # forgotten immediately regardless

    def test_a_host_that_would_prompt_for_a_password_is_left_alone(self):
        from job_manager.models import BACKEND_PARAMIKO

        self.store.hosts.clear()
        self.store.add_host(
            make_host(id="ask", name="asks", backend=BACKEND_PARAMIKO, ask_password=True)
        )
        dialog = self.monitor()

        dialog._sample_all()

        self.assertNotIn("ask", self.transports)

    def test_openssh_is_asked_far_less_often_than_a_kept_connection(self):
        # OpenSSH spawns a whole ssh process per command -- on Windows it
        # cannot multiplex -- so a two-second cadence is a fresh connect,
        # handshake and authentication every two seconds. A burst of those
        # trips sshd's own throttling, which arrives here as a timeout on a
        # perfectly healthy host.
        from job_manager.host_monitor import DEFAULT_INTERVAL_SECONDS, OPENSSH_INTERVAL_SECONDS

        dialog = self.monitor()
        self.assertEqual(dialog.spin_interval.value(), OPENSSH_INTERVAL_SECONDS)

        from job_manager.models import BACKEND_LOCAL

        self.store.hosts.clear()
        self.store.add_host(make_host(id="here", name="this machine", backend=BACKEND_LOCAL))
        self.assertEqual(self.monitor().spin_interval.value(), DEFAULT_INTERVAL_SECONDS)

    def test_the_interval_is_adjustable(self):
        dialog = self.monitor()
        dialog.spin_interval.setValue(30)
        self.assertEqual(dialog.sampler._timer.interval(), 30000)

    def test_a_host_that_failed_is_asked_less_often(self):
        self.transports[self.host.id] = CountingTransport(fail="timed out")
        dialog = self.monitor()
        after_first = self.transports[self.host.id].runs

        dialog._sample_all()

        # Skipped rather than retried: asking an unreachable host every tick
        # for as long as the window is open is a denial of service against
        # one's own cluster.
        self.assertEqual(self.transports[self.host.id].runs, after_first)
        self.assertIn("retrying in", dialog.cards[self.host.id].lbl_state.text())

    def test_the_wait_doubles_while_it_keeps_failing(self):
        self.transports[self.host.id] = CountingTransport(fail="timed out")
        dialog = self.monitor()
        first = dialog.sampler._backoff[self.host.id]

        for _ in range(20):
            dialog._sample_all()

        self.assertGreater(dialog.sampler._backoff[self.host.id], first)

    def test_a_host_that_comes_back_is_asked_normally_again(self):
        transport = CountingTransport(fail="timed out")
        self.transports[self.host.id] = transport
        dialog = self.monitor()
        transport.fail = ""

        for _ in range(5):
            dialog._sample_all()

        self.assertNotIn(self.host.id, dialog.sampler._backoff)
        self.assertNotIn(self.host.id, dialog.sampler._skip_ticks)


class TestTheButtonOnTheMonitor(DialogTestCase):
    def setUp(self):
        super().setUp()
        self.dialog = JobsDialog(self.service)
        self.addCleanup(self.dialog.deleteLater)

    def test_one_window_at_a_time(self):
        self.dialog.open_host_monitor()
        first = self.dialog._host_monitor
        self.addCleanup(first.deleteLater)

        self.dialog.open_host_monitor()

        self.assertIs(self.dialog._host_monitor, first)

    def test_closing_it_lets_the_next_one_be_built(self):
        self.dialog.open_host_monitor()
        opened = self.dialog._host_monitor
        opened.reject()
        self.assertIsNone(self.dialog._host_monitor)


class TestElapsedTicks(DialogTestCase):
    """Elapsed used to advance in poll-sized jumps, two minutes by default."""

    def setUp(self):
        super().setUp()
        self.store.add_job(
            Job(id="j1", name="opt", host_id=self.host.id, state="RUNNING", submitted_at=1.0)
        )
        self.dialog = JobsDialog(self.service)
        self.addCleanup(self.dialog.deleteLater)
        self.seen = []
        self.dialog.model.dataChanged.connect(
            lambda tl, br, roles=None: self.seen.append((tl.row(), tl.column()))
        )

    def test_it_repaints_only_the_elapsed_column(self):
        from job_manager.jobs_dialog import COLUMNS

        self.dialog.show()
        self.dialog._tick_elapsed()
        self.assertEqual(self.seen, [(0, COLUMNS.index("Elapsed"))])

    def test_a_finished_job_is_left_alone(self):
        self.store.jobs["j1"].touch("DONE")
        self.dialog.show()

        self.dialog._tick_elapsed()

        self.assertEqual(self.seen, [])

    def test_a_hidden_window_paints_nothing(self):
        self.dialog.hide()
        self.dialog._tick_elapsed()
        self.assertEqual(self.seen, [])

    def test_the_timer_runs_once_a_second(self):
        self.assertTrue(self.dialog._ticker.isActive())
        self.assertEqual(self.dialog._ticker.interval(), 1000)


class TestTheRowMenu(DialogTestCase):
    """Right click offers the same actions as the buttons, disabled alike."""

    def setUp(self):
        super().setUp()
        self.store.add_job(
            Job(
                id="j1",
                name="opt",
                host_id=self.host.id,
                state="RUNNING",
                remote_dir="~/work/opt",
                log_file="job.log",
            )
        )
        self.dialog = JobsDialog(self.service)
        self.addCleanup(self.dialog.deleteLater)
        self.dialog.table.selectRow(0)

    def menu_entries(self):
        from unittest.mock import patch

        from PySide6.QtCore import QPoint

        menu = self.dialog.menu_job
        with patch.object(menu, "exec", return_value=None) as execute:
            self.dialog._show_row_menu(QPoint(1, 1))
        return (
            [action for action in menu.actions() if not action.isSeparator()]
            if execute.called
            else []
        )

    def test_every_button_is_offered(self):
        labels = [action.text() for action in self.menu_entries()]
        for expected in ("Log", "Details", "Download", "Resubmit", "Remove"):
            self.assertIn(expected, labels)

    def test_an_action_that_cannot_run_is_disabled(self):
        # With no directory on the host and no files here, there is nothing to browse.
        self.dialog.selected_job().remote_dir = ""
        self.dialog._update_actions()
        entries = {action.text(): action for action in self.menu_entries()}
        self.assertFalse(entries["Job Files"].isEnabled())
        self.assertTrue(entries["Details"].isEnabled())

    def test_it_matches_the_buttons_exactly(self):
        # Driven from the buttons, so the two cannot disagree about what is
        # possible for a job.
        entries = {action.text(): action.isEnabled() for action in self.menu_entries()}
        for button in (
            self.dialog.btn_tail,
            self.dialog.btn_download,
            self.dialog.job_actions["remove"],
        ):
            self.assertEqual(entries[button.text()], button.isEnabled(), button.text())

    def test_no_menu_without_a_job(self):
        self.store.remove_job("j1")
        self.dialog.model.reload()
        self.assertEqual(self.menu_entries(), [])


class TestChoosingWhatToDownload(DialogTestCase):
    """Download lists the job directory rather than fetching in silence."""

    def setUp(self):
        super().setUp()
        self.job = Job(
            id="j1",
            name="opt",
            host_id=self.host.id,
            state="DONE",
            rc=0,
            remote_dir="~/work/opt",
            log_file="job.log",
            fetch_globs=["*.out"],
        )
        self.store.add_job(self.job)
        self.dialog = JobsDialog(self.service)
        self.addCleanup(self.dialog.deleteLater)
        self.dialog.table.selectRow(0)

    def chooser(self, listing="mol.out\nmol.gbw\njob.log\nsub/\n"):
        from unittest.mock import patch

        from job_manager.download_dialog import DownloadDialog

        # The chooser lists the tree, not one directory: it wants to show the
        # scratch folder nobody wrote a pattern for.
        self.transport.when("find", stdout=listing)
        captured = {}
        with patch.object(
            DownloadDialog, "exec", lambda self: captured.setdefault("d", self) and 0
        ):
            self.dialog._download_selected()
        return captured.get("d")

    def listed(self, dialog):
        """Every file in the tree, by its path relative to the job directory."""
        from job_manager.download_dialog import PATH_ROLE

        return [item.data(0, PATH_ROLE) for item in dialog._leaves()]

    def test_it_lists_the_job_directory(self):
        dialog = self.chooser()
        self.assertIsNotNone(dialog)
        self.addCleanup(dialog.deleteLater)
        self.assertIn("mol.out", self.listed(dialog))
        self.assertIn("mol.gbw", self.listed(dialog))

    def test_the_wrappers_log_is_offered_but_not_ticked(self):
        # Never fetched by a pattern, always available to take deliberately.
        dialog = self.chooser()
        self.addCleanup(dialog.deleteLater)
        self.assertIn("job.log", self.listed(dialog))
        self.assertNotIn("job.log", dialog.chosen())

    def test_a_sub_directory_is_a_branch(self):
        dialog = self.chooser(listing="mol.out\nscratch/tmp.xyz\nscratch/deep/a.out\n")
        self.addCleanup(dialog.deleteLater)
        self.assertIn("scratch/deep/a.out", self.listed(dialog))
        top = [dialog.tree.topLevelItem(i).text(0) for i in range(dialog.tree.topLevelItemCount())]
        self.assertIn("scratch", top)

    def test_ticking_a_folder_takes_what_is_under_it(self):
        dialog = self.chooser(listing="mol.out\nscratch/tmp.xyz\nscratch/deep/a.out\n")
        self.addCleanup(dialog.deleteLater)

        folder = [
            dialog.tree.topLevelItem(i)
            for i in range(dialog.tree.topLevelItemCount())
            if dialog.tree.topLevelItem(i).text(0) == "scratch"
        ][0]
        folder.setCheckState(0, Qt.CheckState.Checked)

        self.assertIn("scratch/deep/a.out", dialog.chosen())
        self.assertIn("scratch/tmp.xyz", dialog.chosen())

    def test_what_matched_is_ticked_and_the_rest_is_not(self):
        dialog = self.chooser()
        self.addCleanup(dialog.deleteLater)
        self.assertEqual(dialog.chosen(), ["mol.out"])

    def test_nothing_matching_says_so_and_suggests_the_outputs(self):
        # The case the dialog exists for: a finished job that appears to have
        # produced nothing because the patterns were wrong. What the names say
        # is an output is ticked, so there is something to press Download on.
        self.job.fetch_globs = ["*.nothing"]
        dialog = self.chooser()
        self.addCleanup(dialog.deleteLater)

        self.assertIn("Nothing matched", dialog.lbl_headline.text())
        self.assertIn("mol.out", dialog.chosen())
        self.assertEqual(len(self.listed(dialog)), 3)

    def test_the_wrappers_log_is_never_suggested(self):
        # It is this plugin's file, not a result, whatever the patterns say.
        self.job.fetch_globs = ["*.nothing"]
        dialog = self.chooser()
        self.addCleanup(dialog.deleteLater)
        self.assertNotIn("job.log", dialog.chosen())

    def test_an_empty_directory_says_that_instead(self):
        dialog = self.chooser(listing="")
        self.addCleanup(dialog.deleteLater)
        self.assertIn("empty", dialog.lbl_headline.text())

    def test_nothing_is_fetched_until_the_dialog_is_accepted(self):
        # Pressing Download opens the chooser; it does not start a transfer.
        self.chooser()
        self.assertFalse(self.job.downloaded)

    def test_ticking_more_and_accepting_fetches_exactly_those(self):
        from unittest.mock import patch

        from job_manager.download_dialog import DownloadDialog

        self.transport.when("ls -p", stdout="mol.out\nmol.gbw\n")
        with (
            patch.object(DownloadDialog, "exec", return_value=1),
            patch.object(DownloadDialog, "chosen", return_value=["mol.out", "mol.gbw"]),
            patch.object(DownloadDialog, "folder", return_value=self.tmp),
            patch.object(self.service, "download") as download,
        ):
            self.dialog._download_selected()

        download.assert_called_once()
        self.assertEqual(download.call_args.kwargs["names"], ["mol.out", "mol.gbw"])
        self.assertEqual(download.call_args.kwargs["into"], self.tmp)

    def test_the_tick_buttons_work_on_a_selection(self):
        dialog = self.chooser()
        self.addCleanup(dialog.deleteLater)
        item = dialog.tree.topLevelItem(1)
        item.setSelected(True)

        dialog._set_selected(Qt.CheckState.Checked)

        self.assertIn(item.text(0), dialog.chosen())

    def test_download_is_refused_while_nothing_is_ticked(self):
        # Nothing matched and nothing looks like an output either.
        self.job.fetch_globs = ["*.nothing"]
        dialog = self.chooser(listing="notes.txt\ncore.12345\n")
        self.addCleanup(dialog.deleteLater)
        self.assertEqual(dialog.chosen(), [])
        self.assertFalse(dialog.btn_download.isEnabled())


class TestOpeningAJobList(DialogTestCase):
    """The counterparts to Save As..., at the head of the list row."""

    def setUp(self):
        super().setUp()
        self.dialog = JobsDialog(self.service)
        self.addCleanup(self.dialog.deleteLater)

    def test_both_buttons_are_there(self):
        self.assertEqual(self.dialog.job_actions["open_default"].text(), "Default List")
        self.assertEqual(self.dialog.job_actions["open_list"].text(), "Open List...")

    def test_open_goes_back_to_the_plugins_own_list(self):
        import os

        other = os.path.join(self.tmp, "other.pmejbs")
        self.store.use_jobs_file(other)
        self.assertNotEqual(self.store.jobs_path, self.store.default_jobs_path)

        self.dialog.job_actions["open_default"].trigger()

        self.assertEqual(self.store.jobs_path, self.store.default_jobs_path)

    def test_open_dots_opens_the_file_that_was_chosen(self):
        import os
        from unittest.mock import patch

        from PySide6.QtWidgets import QFileDialog

        path = os.path.join(self.tmp, "saved.pmejbs")
        self.dialog._export_to(path, ".pmejbs") if hasattr(self.dialog, "_export_to") else None
        with (
            patch.object(QFileDialog, "getOpenFileName", return_value=(path, "")),
            patch.object(self.dialog, "open_job_list") as opened,
        ):
            self.dialog.job_actions["open_list"].trigger()

        opened.assert_called_once_with(path)

    def test_cancelling_the_picker_opens_nothing(self):
        from unittest.mock import patch

        from PySide6.QtWidgets import QFileDialog

        with (
            patch.object(QFileDialog, "getOpenFileName", return_value=("", "")),
            patch.object(self.dialog, "open_job_list") as opened,
        ):
            self.dialog.job_actions["open_list"].trigger()

        opened.assert_not_called()


class TestTheCardsStack(HostMonitorTestCase):
    """Cards go in a grid, as many columns as the window has room for."""

    def eight_hosts(self):
        for index in range(7):
            self.store.add_host(make_host(id=f"h{index}", name=f"host {index}"))

    def test_a_narrow_window_is_one_column(self):
        self.eight_hosts()
        dialog = self.monitor()
        dialog.resize(360, 600)
        dialog._relayout()

        positions = [dialog.grid.getItemPosition(i)[:2] for i in range(dialog.grid.count())]
        self.assertTrue(all(column == 0 for _row, column in positions), positions)

    def test_a_wide_window_uses_the_room(self):
        self.eight_hosts()
        dialog = self.monitor()
        dialog.resize(1400, 600)
        dialog._relayout()

        columns = {dialog.grid.getItemPosition(i)[1] for i in range(dialog.grid.count())}
        self.assertGreater(len(columns), 1)

    def test_every_card_is_placed_exactly_once(self):
        self.eight_hosts()
        dialog = self.monitor()
        dialog.resize(1000, 600)
        dialog._relayout()

        placed = [dialog.grid.itemAt(i).widget() for i in range(dialog.grid.count())]
        for card in dialog.cards.values():
            self.assertEqual(placed.count(card), 1, card.host.name)

    def test_relayout_is_skipped_when_the_column_count_is_unchanged(self):
        # resizeEvent fires on every pixel of a drag; rebuilding the grid each
        # time would fight the user's mouse.
        self.eight_hosts()
        dialog = self.monitor()
        dialog.resize(1000, 600)
        dialog._relayout()
        self.assertGreater(dialog._laid_out_for, 1)

        with unittest.mock.patch.object(
            dialog.grid, "addWidget", wraps=dialog.grid.addWidget
        ) as placed:
            dialog.resize(1010, 600)
            dialog._relayout()

        placed.assert_not_called()


class TestTheCardResponds(HostMonitorTestCase):
    def test_dark_mode_is_off_by_default_and_remembered(self):
        dialog = self.monitor()
        self.assertFalse(dialog.action_dark.isChecked())

        dialog.action_dark.setChecked(True)

        self.assertTrue(self.store.get_pref("host_monitor_dark", False))
        self.assertTrue(self.monitor().action_dark.isChecked())

    def test_dark_mode_changes_this_window_only(self):
        from PySide6.QtGui import QPalette

        dialog = self.monitor()
        before = dialog.palette().color(QPalette.ColorRole.Window).name()
        card_before = dialog.cards[self.host.id].styleSheet()

        dialog.action_dark.setChecked(True)

        self.assertNotEqual(dialog.palette().color(QPalette.ColorRole.Window).name(), before)
        # And the cards follow. They carry a style sheet, which resolves their
        # own palette -- so they are restyled from the window's palette rather
        # than left to read their own.
        self.assertNotEqual(dialog.cards[self.host.id].styleSheet(), card_before)

    def test_the_graphs_are_green_and_blue(self):
        from job_manager.host_monitor import GRAPH_LOAD, GRAPH_MEMORY

        dialog = self.monitor()
        card = dialog.cards[self.host.id]
        self.assertEqual(card.graph_load.color.name(), GRAPH_LOAD.name())
        self.assertEqual(card.graph_memory.color.name(), GRAPH_MEMORY.name())


class TestTheDarkToggleGoesBothWays(HostMonitorTestCase):
    """Turning it off must give back the palette the window started with."""

    def palette_name(self, dialog):
        from PySide6.QtGui import QPalette

        return dialog.palette().color(QPalette.ColorRole.Window).name()

    def test_off_restores_exactly_what_was_there(self):
        dialog = self.monitor()
        before = self.palette_name(dialog)

        dialog.action_dark.setChecked(True)
        dialog.action_dark.setChecked(False)

        self.assertEqual(self.palette_name(dialog), before)

    def test_every_role_comes_back_not_only_the_ones_dark_mode_set(self):
        # Building the dark palette from scratch left Light, Midlight, Dark
        # and Shadow at defaults, and the mixture came back muddy.
        from PySide6.QtGui import QPalette

        dialog = self.monitor()
        roles = (
            QPalette.ColorRole.Window,
            QPalette.ColorRole.Base,
            QPalette.ColorRole.Text,
            QPalette.ColorRole.Light,
            QPalette.ColorRole.Midlight,
            QPalette.ColorRole.Dark,
            QPalette.ColorRole.Shadow,
            QPalette.ColorRole.Button,
        )
        before = {role: dialog.palette().color(role).name() for role in roles}

        dialog.action_dark.setChecked(True)
        dialog.action_dark.setChecked(False)

        after = {role: dialog.palette().color(role).name() for role in roles}
        self.assertEqual(after, before)

    def test_the_card_style_comes_back_with_the_palette(self):
        # Turning the toggle off has to undo the card as exactly as it undoes
        # the window; a half-restored pair is what read as muddy brown.
        dialog = self.monitor()
        card = dialog.cards[self.host.id]
        before = card.styleSheet()

        dialog.action_dark.setChecked(True)
        dialog.action_dark.setChecked(False)

        self.assertEqual(card.styleSheet(), before)


class TestAFailedProbeIsNotAnAlarm(HostMonitorTestCase):
    """A host that did not answer is shown on its card, not in the log."""

    def test_it_is_logged_at_debug_not_warning(self):
        self.transports[self.host.id] = CountingTransport(fail="timed out after 15s")

        with self.assertLogs("root", level="DEBUG") as caught:
            self.monitor()

        levels = {record.levelname for record in caught.records if "background task" in record.msg}
        self.assertEqual(levels, {"DEBUG"})

    def test_other_work_still_warns(self):
        # The quiet flag is per call, not a global loosening.
        from job_manager.tasks import run_async

        class Pool:
            def start(self, task, *a, **k):
                task.run_sync()

        def boom():
            raise RuntimeError("something nobody expected")

        with self.assertLogs("root", level="WARNING") as caught:
            run_async(Pool(), boom, on_error=lambda _m: None)

        self.assertTrue(any("background task" in record.msg for record in caught.records))


class TestTheChosenIntervalSticks(HostMonitorTestCase):
    def test_a_setting_survives_reopening(self):
        dialog = self.monitor()
        dialog.spin_interval.setValue(2)

        again = self.monitor()

        self.assertEqual(again.spin_interval.value(), 2)
        self.assertEqual(again.sampler._timer.interval(), 2000)

    def test_the_backend_default_applies_only_until_then(self):
        from job_manager.host_monitor import OPENSSH_INTERVAL_SECONDS

        self.assertEqual(self.monitor().spin_interval.value(), OPENSSH_INTERVAL_SECONDS)
        self.assertEqual(self.store.get_pref("host_monitor_interval", 0), 0)


class TestItOpensWideEnoughToCompare(HostMonitorTestCase):
    def test_two_columns_out_of_the_box(self):
        # One column reads as a list of three things; two is where the panel
        # becomes something you compare machines across.
        for index in range(3):
            self.store.add_host(make_host(id=f"h{index}", name=f"host {index}"))
        dialog = self.monitor()

        self.assertGreaterEqual(dialog.width(), 2 * dialog.CARD_WIDTH)
        self.assertEqual(dialog._columns(), 2)


class TestCPUMeterAndSparklineRenaming(HostMonitorTestCase):
    """Verifies that the primary meter and sparkline are labeled CPU and alias load."""

    def test_meter_and_sparkline_labeled_cpu(self):
        from job_manager.host_monitor import HostCard

        card = HostCard(self.host)
        self.addCleanup(card.deleteLater)
        self.assertEqual(card.meter_cpu.caption, "CPU")
        self.assertEqual(card.graph_cpu.caption, "CPU")

    def test_load_aliases_point_to_cpu_widgets(self):
        dialog = self.monitor()
        card = dialog.cards[self.host.id]
        self.assertIs(card.meter_load, card.meter_cpu)
        self.assertIs(card.graph_load, card.graph_cpu)

    def test_graph_cpu_constant_exported(self):
        from job_manager.host_monitor import GRAPH_CPU, GRAPH_LOAD

        self.assertEqual(GRAPH_CPU.name(), GRAPH_LOAD.name())


class TestHostMonitorIndependentWindow(HostMonitorTestCase):
    """Host monitor behaves as a separate top-level independent window."""

    def test_open_host_monitor_creates_parentless_window(self):
        dialog = JobsDialog(self.service)
        self.addCleanup(dialog.deleteLater)
        dialog.open_host_monitor()
        monitor = dialog._host_monitor
        self.assertIsNotNone(monitor)
        self.addCleanup(monitor.deleteLater)
        self.assertIsNone(monitor.parent())
        self.assertTrue(bool(monitor.windowFlags() & Qt.WindowType.Window))
        self.assertFalse(monitor.testAttribute(Qt.WidgetAttribute.WA_QuitOnClose))

    def test_reopen_host_monitor_raises_existing_window(self):
        dialog = JobsDialog(self.service)
        self.addCleanup(dialog.deleteLater)
        dialog.open_host_monitor()
        first_monitor = dialog._host_monitor
        self.addCleanup(first_monitor.deleteLater)
        dialog.open_host_monitor()
        self.assertIs(dialog._host_monitor, first_monitor)

    def test_the_menus_host_monitor_is_the_one_raised(self):
        # Opened from Extensions > Job Manager > Host Monitor, it is registered
        # with the host; the job monitor's button must raise that one rather
        # than open a second window sampling the same hosts.
        from unittest.mock import MagicMock, patch

        import job_manager

        existing = MagicMock()
        context = MagicMock()
        context.get_window.return_value = existing
        dialog = JobsDialog(self.service)
        self.addCleanup(dialog.deleteLater)
        with patch.object(job_manager, "_context", context):
            dialog.open_host_monitor()
        existing.raise_.assert_called_once_with()
        self.assertIsNone(dialog._host_monitor)


class TestDisabledHosts(HostMonitorTestCase):
    """Disabled hosts are hidden and are skipped by the sampler."""

    def _add_disabled_host(self):
        from .fakes import make_host

        host = make_host(id="disabled_one", name="offline", enabled=False)
        self.store.add_host(host)
        return host

    def test_a_disabled_host_is_skipped_by_sampling(self):
        self._add_disabled_host()
        dialog = self.monitor()
        ids = [host.id for host in dialog.sampler.hosts()]
        self.assertNotIn("disabled_one", ids)
        self.assertIn(self.host.id, ids)

    def test_a_disabled_host_has_no_card(self):
        self._add_disabled_host()
        dialog = self.monitor()
        self.assertNotIn("disabled_one", dialog.cards)

    def test_enabled_host_returns_without_losing_visibility_choice(self):
        self._add_disabled_host()
        dialog = self.monitor()
        dialog.set_visible_hosts([self.host.id])
        self.store.hosts["disabled_one"].enabled = True
        dialog._sync_cards()
        self.assertIn("disabled_one", dialog.cards)

    def test_an_enabled_host_card_is_not_dimmed(self):
        dialog = self.monitor()
        card = dialog.cards[self.host.id]
        self.assertTrue(card.isEnabled())
        self.assertIsNone(card.graphicsEffect())


class TestThreadScaledMeter(HostMonitorTestCase):
    """The CPU meter reads thread usability, matching its own label."""

    def test_label_and_meter_agree_on_threads(self):
        self.transports[self.host.id] = CountingTransport(
            output="cores=8\nthreads=16\nload=8.0 8.0 8.0\nmem_total=64000\nmem_free=16000\n"
        )
        dialog = self.monitor()
        card = dialog.cards[self.host.id]
        self.assertIn("16 threads", card.lbl_state.text())
        self.assertAlmostEqual(card.meter_cpu.fraction, 0.5)
        self.assertIn("16 threads", card.meter_cpu.toolTip())


class TestTheThreeLoadAverages(HostMonitorTestCase):
    """The card shows 1, 5 and 15 minutes, not one number standing for all three."""

    def card_for(self, output: str):
        self.transports[self.host.id] = CountingTransport(output=output)
        dialog = self.monitor()
        return dialog.cards[self.host.id]

    def test_all_three_are_on_the_card(self):
        card = self.card_for(
            "cores=8\nthreads=8\nload=1.60\nloadavg=0.35 0.44 0.51\n"
            "mem_total=64000\nmem_free=16000\n"
        )
        self.assertEqual(card.lbl_load_avg.text(), "load avg 0.35  0.44  0.51")
        self.assertIn("1, 5 and 15", card.lbl_load_avg.toolTip())

    def test_the_meter_still_reads_the_instant_value(self):
        # The averages are a second reading beside the meter, not its source.
        card = self.card_for("cores=8\nthreads=8\nload=4.00\nloadavg=0.35 0.44 0.51\n")
        self.assertAlmostEqual(card.meter_cpu.fraction, 0.5)

    def test_a_host_that_reports_none_shows_none(self):
        # Windows keeps no load average; an invented one would be worse than a
        # blank line.
        card = self.card_for("cores=8\nthreads=8\nload=4.00\n")
        self.assertNotIn("load avg", card.lbl_load_avg.text())


class TestClosingItOnlyTearsDownOnce(HostMonitorTestCase):
    """Every route out of a QDialog funnels through done().

    closeEvent() calls reject(), and reject() and accept() both call done(), so
    overriding all four ran the whole teardown three times on a single close --
    three settings writes, three disconnect sweeps, three passes over the open
    transports. Nothing broke, because each step happens to be idempotent, but
    it was four copies of one sequence with nothing keeping them in step.
    """

    def teardown_count(self, route: str):
        from job_manager.host_monitor import HostMonitorDialog

        calls = []
        original = HostMonitorDialog._disconnect_signals

        def counted(dialog_self):
            calls.append(1)
            original(dialog_self)

        dialog = self.monitor()
        dialog.show()
        finished = []
        dialog.finished.connect(lambda *_: finished.append(1))
        with unittest.mock.patch.object(HostMonitorDialog, "_disconnect_signals", counted):
            getattr(dialog, route)()
        return len(calls), len(finished)

    def test_closing_it_tears_down_once(self):
        self.assertEqual(self.teardown_count("close")[0], 1)

    def test_rejecting_it_tears_down_once(self):
        self.assertEqual(self.teardown_count("reject")[0], 1)

    def test_accepting_it_tears_down_once(self):
        self.assertEqual(self.teardown_count("accept")[0], 1)

    def test_finished_still_fires(self):
        # What deregisters the window key, so the next open builds a live one
        # rather than raising a dialog whose signals are already torn down.
        # Swallowing the close event to save a teardown would have cost this.
        for route in ("close", "reject", "accept"):
            with self.subTest(route=route):
                self.assertEqual(self.teardown_count(route)[1], 1)

    def test_the_settings_are_written_once(self):
        dialog = self.monitor()
        dialog.show()
        with unittest.mock.patch.object(dialog, "_save_settings") as saved:
            dialog.close()
        self.assertEqual(saved.call_count, 1)

    def test_a_window_never_shown_still_stops_sampling(self):
        # QDialog::closeEvent only calls reject() when the dialog is visible,
        # so done() alone does not cover this: a monitor built and closed
        # without ever being shown would keep its timer and go on asking every
        # host over SSH for the rest of the session.
        dialog = self.monitor()
        self.assertTrue(dialog.sampler._timer.isActive())
        dialog.close()
        self.assertFalse(dialog.sampler._timer.isActive())

    def test_a_window_never_shown_hands_its_transports_back(self):
        dialog = self.monitor()
        dialog._sample_all()
        self.assertTrue(dialog.sampler._transports)
        dialog.close()
        self.assertFalse(dialog.sampler._transports)

    def test_tearing_down_twice_is_harmless(self):
        dialog = self.monitor()
        dialog.close()
        dialog.reject()
        self.assertFalse(dialog.sampler._timer.isActive())


class TestTheWebView(HostMonitorTestCase):
    """The web view belongs to the service now, not to this window."""

    def test_opening_the_window_starts_no_socket(self):
        # A socket nobody asked for is the wrong thing to open by surprise,
        # and this window opens on its own for anyone who uses the plugin.
        self.monitor()
        self.assertFalse(self.web().running)

    def test_closing_the_window_leaves_the_web_view_serving(self):
        # The reported blank page: the socket went with the window, and a
        # phone's saved link loaded nothing until the window was reopened.
        web = self.web()
        web.start()
        dialog = self.monitor()
        dialog._teardown()
        self.assertTrue(web.running)

    def test_the_window_and_the_page_share_one_probe_per_host(self):
        web = self.web()
        web.start()
        web._on_request()
        dialog = self.monitor()
        self.assertIs(dialog.sampler, web.sampler)
        self.assertEqual(len(self.transports), 1)

    def test_closing_the_window_keeps_sampling_while_the_page_is_watched(self):
        web = self.web()
        web.start()
        web._on_request()
        dialog = self.monitor()
        dialog._teardown()
        self.assertTrue(web.sampler._timer.isActive())
        self.assertEqual(self.transports[self.host.id].closes, 0)

    def test_a_sample_the_page_took_is_on_the_card_at_once(self):
        web = self.web()
        web.start()
        web._on_request()
        # A probe still in flight, so the window's own ask is skipped and the
        # card can only have its numbers from what the page's sampling took.
        web.sampler._busy.add(self.host.id)
        dialog = self.monitor()
        self.assertEqual(dialog.cards[self.host.id].meter_load.detail, "20%")


class TestTheWebDialog(HostMonitorTestCase):
    """The Run button, and the link that has to reach another device."""

    def setUp(self):
        super().setUp()
        # Never the real CLI. It is installed on some machines and not others,
        # so a test that shells out passes for a different reason on each --
        # and "is Tailscale present" is precisely what several of these assert.
        for name, value in (
            ("tailscale_available", lambda: True),
            ("tailscale_dns_name", lambda: "mybox.tail1234.ts.net"),
        ):
            patcher = unittest.mock.patch(f"job_manager.web_monitor_dialog.{name}", value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def dialog_for(self):
        from job_manager.web_monitor_dialog import WebMonitorDialog

        window = WebMonitorDialog(self.web(), parent=None)
        self.addCleanup(window.deleteLater)
        return window

    def test_the_link_names_the_machine_rather_than_a_placeholder(self):
        self.web().start()
        window = self.dialog_for()
        text = window.row_tailnet.field.text()
        self.assertIn("mybox.tail1234.ts.net", text)
        self.assertNotIn("<machine>", text)

    def test_the_tailnet_link_is_copyable_not_a_label(self):
        # It is the one string that has to get to a phone; a QLabel in a
        # dialog cannot be selected, let alone copied.
        from PySide6.QtWidgets import QLineEdit

        self.web().start()
        window = self.dialog_for()
        self.assertIsInstance(window.row_tailnet.field, QLineEdit)
        self.assertIn(self.web().server.token, window.row_tailnet.field.text())

    def test_copy_puts_the_link_on_the_clipboard(self):
        from PySide6.QtWidgets import QApplication

        self.web().start()
        window = self.dialog_for()
        window.row_tailnet.button.click()
        self.assertEqual(QApplication.clipboard().text(), window.row_tailnet.field.text())

    def test_run_publishes_the_port_that_is_actually_bound(self):
        self.web().start()
        window = self.dialog_for()
        seen = {}

        def fake(port):
            seen["port"] = port
            return True, ""

        with (
            unittest.mock.patch("job_manager.web_monitor_dialog.serve_on_tailnet", fake),
            unittest.mock.patch(
                "job_manager.web_monitor_dialog.QMessageBox.information", lambda *a, **k: None
            ),
        ):
            window.btn_serve.click()
        self.assertEqual(seen["port"], self.web().server.port)

    def test_a_tailscale_failure_is_shown_and_not_claimed_as_success(self):
        self.web().start()
        window = self.dialog_for()
        shown = {}

        def warn(parent, title, text):
            shown["text"] = text

        with (
            unittest.mock.patch(
                "job_manager.web_monitor_dialog.serve_on_tailnet",
                lambda port: (False, "not logged in"),
            ),
            unittest.mock.patch("job_manager.web_monitor_dialog.QMessageBox.warning", warn),
        ):
            window.btn_serve.click()
        self.assertIn("not logged in", shown["text"])
        self.assertFalse(window._served)

    def test_unpublish_is_offered_only_after_this_dialog_published(self):
        # Tailscale may already be serving something that is not ours, and a
        # reset would withdraw that too.
        self.web().start()
        window = self.dialog_for()
        self.assertFalse(window.btn_unserve.isEnabled())

    def test_nothing_is_offered_while_the_server_is_stopped(self):
        window = self.dialog_for()
        self.assertFalse(window.btn_serve.isEnabled())
        self.assertEqual(window.row_tailnet.field.text(), "")


class TestTheRunButtonDoesNotFreezeTheWindow(HostMonitorTestCase):
    """The reported hang: pressing Run locked the whole application.

    tailscale serve waits on a certificate the first time, and the readiness
    check is a subprocess of its own, so neither can happen on the GUI thread.
    """

    def setUp(self):
        super().setUp()
        for name, value in (
            ("tailscale_available", lambda: True),
            ("tailscale_dns_name", lambda: "mybox.tail1234.ts.net"),
        ):
            patcher = unittest.mock.patch(f"job_manager.web_monitor_dialog.{name}", value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def dialog(self):
        from job_manager.web_monitor_dialog import WebMonitorDialog

        self.web().start()
        window = WebMonitorDialog(self.web(), parent=None)
        self.addCleanup(window.deleteLater)
        return window

    def test_the_work_is_handed_to_the_pool_not_called_inline(self):
        window = self.dialog()
        dispatched = {}

        def fake_run_async(pool, fn, on_success=None, on_error=None, **kwargs):
            dispatched["fn"] = fn

        with (
            unittest.mock.patch("job_manager.web_monitor_dialog.run_async", fake_run_async),
            unittest.mock.patch(
                "job_manager.web_monitor_dialog.serve_on_tailnet",
                lambda port: self.fail("serve ran on the GUI thread"),
            ),
        ):
            window.btn_serve.click()
        self.assertIn("fn", dispatched)

    def test_unpublish_goes_off_thread_too(self):
        window = self.dialog()
        dispatched = {}

        with (
            unittest.mock.patch(
                "job_manager.web_monitor_dialog.run_async",
                lambda pool, fn, **kw: dispatched.setdefault("fn", fn),
            ),
            unittest.mock.patch(
                "job_manager.web_monitor_dialog.stop_serving_on_tailnet",
                lambda: self.fail("reset ran on the GUI thread"),
            ),
        ):
            window.btn_unserve.setEnabled(True)
            window.btn_unserve.click()
        self.assertIn("fn", dispatched)

    def test_a_second_press_while_one_is_in_flight_is_ignored(self):
        # Two overlapping `tailscale serve` calls is not a thing to allow, and
        # the button is what stops it.
        window = self.dialog()
        started = []

        with unittest.mock.patch(
            "job_manager.web_monitor_dialog.run_async",
            lambda pool, fn, **kw: started.append(fn),
        ):
            window.btn_serve.click()
            window.btn_serve.click()
        self.assertEqual(len(started), 1)
        self.assertTrue(window._busy)
        self.assertFalse(window.btn_serve.isEnabled())


class TestTheLinkSurvivesARestart(HostMonitorTestCase):
    """What the persisted token buys, from the dialog's side."""

    def setUp(self):
        super().setUp()
        for name, value in (
            ("tailscale_available", lambda: True),
            ("tailscale_dns_name", lambda: "mybox.tail1234.ts.net"),
        ):
            patcher = unittest.mock.patch(f"job_manager.web_monitor_dialog.{name}", value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_restarting_keeps_the_same_link(self):
        self.web().start()
        token = self.web().server.token
        self.web().stop(remember=False)

        self.web().start()
        self.assertEqual(self.web().server.token, token)

    def test_renewing_changes_it_on_the_running_server(self):
        self.web().start()
        before = self.web().server.token
        after = self.web().renew_token()
        self.assertNotEqual(after, before)
        self.assertEqual(self.web().server.token, after)

    def test_the_dialog_asks_before_cutting_old_links_off(self):
        from job_manager.web_monitor_dialog import WebMonitorDialog
        from PySide6.QtWidgets import QMessageBox

        self.web().start()
        window = WebMonitorDialog(self.web(), parent=None)
        self.addCleanup(window.deleteLater)
        before = self.web().server.token

        with unittest.mock.patch.object(
            QMessageBox, "question", return_value=QMessageBox.StandardButton.No
        ):
            window.btn_renew.click()
        self.assertEqual(self.web().server.token, before, "declining still replaced the token")

        with unittest.mock.patch.object(
            QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes
        ):
            window.btn_renew.click()
        self.assertNotEqual(self.web().server.token, before)


class TestChoosingHosts(HostMonitorTestCase):
    def setUp(self):
        super().setUp()
        self.store.add_host(make_host(id="second", name="second"))
        self.store.add_host(make_host(id="off", name="off", enabled=False))

    def run_chooser(self, accept, untick=()):
        from PySide6.QtWidgets import QCheckBox, QDialog

        seen = {}

        def exec_(dialog):
            for box in dialog.findChildren(QCheckBox):
                seen[box.text()] = box.isChecked()
                if any(box.text().startswith(name + " ") for name in untick):
                    box.setChecked(False)
            return QDialog.DialogCode.Accepted if accept else QDialog.DialogCode.Rejected

        dialog = self.monitor()
        with unittest.mock.patch.object(QDialog, "exec", exec_):
            dialog.choose_hosts()
        return seen

    def test_only_enabled_hosts_are_offered_ticked_when_shown(self):
        seen = self.run_chooser(accept=False)
        self.assertEqual(len(seen), 2)  # The disabled host is not offered.
        self.assertTrue(all(seen.values()))

    def test_unticking_a_host_hides_it(self):
        self.run_chooser(accept=True, untick=("second",))
        self.assertEqual(self.store.get_pref("host_monitor_hidden_hosts"), ["second"])

    def test_cancelling_changes_nothing(self):
        before = self.store.get_pref("host_monitor_hidden_hosts")
        self.run_chooser(accept=False, untick=("second",))
        self.assertEqual(self.store.get_pref("host_monitor_hidden_hosts"), before)


class TestLongErrorDoesNotStretchCard(HostMonitorTestCase):
    """A long transport error elides in the header instead of widening the card."""

    def test_long_error_keeps_card_width_bounded_and_preserves_tooltip(self):
        from PySide6.QtWidgets import QApplication

        dialog = self.monitor()
        card = dialog.cards[self.host.id]
        base_min_w = card.minimumSizeHint().width()
        base_hint_w = card.sizeHint().width()

        long_error = (
            "<urlopen error [WinError 10060] "
            "A connection attempt failed because the connected party did not properly respond "
            "after a period of time, or established connection failed because connected host "
            "has failed to respond> - retrying in 16s"
        )
        card.show_error(long_error)
        QApplication.processEvents()

        self.assertEqual(card.lbl_state.text(), long_error)
        self.assertEqual(card.lbl_state.toolTip(), long_error)
        self.assertEqual(card.toolTip(), long_error)
        self.assertEqual(card.lbl_state.minimumSizeHint().width(), 0)
        self.assertLessEqual(card.minimumSizeHint().width(), base_min_w)
        self.assertLessEqual(card.sizeHint().width(), max(base_hint_w, 340))
        # Rendering with a narrow width exercises paintEvent elision without crashing.
        card.resize(260, card.sizeHint().height())
        card.grab()


if __name__ == "__main__":
    unittest.main()
