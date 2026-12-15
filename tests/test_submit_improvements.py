"""Tests for submit dialog enhancements: auto-download, download all, resource scan, and command suggestions."""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication

from job_manager.models import HostProfile
from job_manager.service import JobService
from job_manager.store import JobStore
from job_manager.submit_dialog import SubmitDialog


@pytest.fixture(scope="session")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def temp_store(tmp_path):
    return JobStore(str(tmp_path))


@pytest.fixture
def service(temp_store):
    svc = JobService(temp_store)
    yield svc
    # Its poller is running, and every wizard made on it would outlive the test.
    for widget in QApplication.topLevelWidgets():
        if isinstance(widget, SubmitDialog) and widget.service is svc:
            widget.close()
            widget.deleteLater()
    svc.shutdown()


def test_submit_dialog_scan_resources_disables_inputs(service, qapp):
    host = HostProfile(id="h1", name="Host1")
    service.store.add_host(host)

    dlg = SubmitDialog(service)
    dlg.chk_scan_resources.setChecked(True)
    assert not dlg.spin_cpus.isEnabled()
    assert not dlg.txt_memory.isEnabled()

    dlg.chk_scan_resources.setChecked(False)
    assert dlg.spin_cpus.isEnabled()
    assert dlg.txt_memory.isEnabled()


def test_submit_dialog_auto_download_is_per_job(service, qapp):
    host = HostProfile(id="h1", name="Host1")
    service.store.add_host(host)

    dlg1 = SubmitDialog(service)
    # Off by default: results stay on the host until asked for.
    assert dlg1.chk_auto_download.isChecked() is False
    dlg1.chk_auto_download.setChecked(True)
    assert service.store.get_pref("auto_download") is False

    # The next window opens on the Settings default, not on the last job's tick.
    dlg2 = SubmitDialog(service)
    assert dlg2.chk_auto_download.isChecked() is False

    service.store.set_pref("auto_download", True)
    assert SubmitDialog(service).chk_auto_download.isChecked() is True


def test_submit_dialog_download_every_output(service, qapp):
    host = HostProfile(id="h1", name="Host1")
    service.store.add_host(host)

    dlg = SubmitDialog(service)
    # Off by default: everything includes scratch files and checkpoints.
    assert dlg.chk_download_all.isChecked() is False

    dlg.chk_auto_download.setChecked(True)
    dlg.chk_download_all.setChecked(True)
    assert service.store.get_pref("download_every_output") is False
    assert dlg._download_choices()["download_all"] is True
    dlg.chk_auto_download.setChecked(False)
    assert dlg._download_choices()["download_all"] is False

    dlg.txt_globs.setText("*.out, *.log")
    preset2 = dlg.collect_preset()
    assert preset2.fetch_globs == ["*.out", "*.log"]


def test_submit_dialog_prefill_evaluates_extensions(service, qapp, tmp_path):
    host = HostProfile(id="h1", name="Host1")
    service.store.add_host(host)

    # Gaussian .gjf file
    gjf = tmp_path / "water.gjf"
    gjf.write_text("# B3LYP/6-31G(d)\n\nwater\n\n0 1\nO 0 0 0\nH 0 0 1\nH 0 1 0\n\n")

    dlg = SubmitDialog(service)
    dlg.prefill(files=[str(gjf)], name="water")
    assert "g16" in dlg.txt_command.text()
    assert "*.chk" in dlg.txt_globs.text() or "*.log" in dlg.txt_globs.text()

    # ORCA .inp file
    inp = tmp_path / "calc.inp"
    inp.write_text("! B3LYP def2-SVP\n* xyz 0 1\nO 0 0 0\nH 0 0 1\nH 0 1 0\n*\n")

    dlg2 = SubmitDialog(service)
    dlg2.prefill(files=[str(inp)], name="calc")
    assert "orca" in dlg2.txt_command.text().lower()


# --- equal-path host detection ----------------------------------------------


def _mirror_host(store, tmp_path, name, folder):
    """A host whose local mirror is ``folder`` under tmp_path."""
    root = tmp_path / folder
    root.mkdir(parents=True, exist_ok=True)
    host = HostProfile(id=f"h-{folder}", name=name, equal_path=str(root))
    store.add_host(host)
    return host, root


def test_a_file_in_a_hosts_mirror_selects_that_host(service, qapp, tmp_path):
    # The detection used to live only in prefill(), so a file that arrived by
    # "Add files..." or a drop onto the open wizard never moved the host --
    # which is every way a user adds one by hand.
    other = HostProfile(id="h-other", name="Other")
    service.store.add_host(other)
    mirror_host, root = _mirror_host(service.store, tmp_path, "Cluster", "share")
    inp = root / "mol.inp"
    inp.write_text("x", encoding="utf-8")

    dlg = SubmitDialog(service)
    dlg.cmb_host.setCurrentIndex(dlg.cmb_host.findData(other.id))
    dlg.add_files([str(inp)])

    assert dlg.current_host().id == mirror_host.id


def test_a_file_outside_every_mirror_leaves_the_host_alone(service, qapp, tmp_path):
    other = HostProfile(id="h-other", name="Other")
    service.store.add_host(other)
    _mirror_host(service.store, tmp_path, "Cluster", "share")
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    inp = outside / "mol.inp"
    inp.write_text("x", encoding="utf-8")

    dlg = SubmitDialog(service)
    dlg.cmb_host.setCurrentIndex(dlg.cmb_host.findData(other.id))
    dlg.add_files([str(inp)])

    assert dlg.current_host().id == other.id


def test_a_host_the_user_picked_is_never_overridden(service, qapp, tmp_path):
    # Detection is a better guess than "whichever was used last"; it is not a
    # better answer than the one the user just gave.
    other = HostProfile(id="h-other", name="Other")
    service.store.add_host(other)
    _mirror_host(service.store, tmp_path, "Cluster", "share")
    inp = tmp_path / "share" / "mol.inp"
    inp.write_text("x", encoding="utf-8")

    dlg = SubmitDialog(service)
    dlg.cmb_host.activated.emit(dlg.cmb_host.findData(other.id))
    dlg.cmb_host.setCurrentIndex(dlg.cmb_host.findData(other.id))
    dlg.add_files([str(inp)])

    assert dlg.current_host().id == other.id


def test_the_most_specific_mirror_wins(service, qapp, tmp_path):
    # Both hosts are right about a file under the inner one; the inner is the
    # useful answer. Started on the outer deliberately, or the combo's own
    # default ordering would decide this instead of the detection.
    outer, _outer_root = _mirror_host(service.store, tmp_path, "Outer", "mnt")
    inner, inner_root = _mirror_host(service.store, tmp_path, "Inner", "mnt/hpc")
    inp = inner_root / "mol.inp"
    inp.write_text("x", encoding="utf-8")

    dlg = SubmitDialog(service)
    dlg.cmb_host.setCurrentIndex(dlg.cmb_host.findData(outer.id))
    assert dlg.current_host().id == outer.id
    dlg.add_files([str(inp)])

    assert dlg.current_host().id == inner.id


# --- a handoff from another plugin ------------------------------------------


def test_a_handoff_opens_on_a_mirrored_host_over_the_last_one_used(service, qapp, tmp_path):
    # An input generator saves wherever the user pointed the save dialog, which
    # is almost never inside a mirror -- so the mirror detection above finds
    # nothing and the wizard fell back to the last host used, downloading every
    # result from a machine whose files were readable here all along.
    plain = HostProfile(id="h-plain", name="Plain")
    service.store.add_host(plain)
    service.store.set_pref("last_host_id", plain.id)
    mirror_host, _root = _mirror_host(service.store, tmp_path, "Cluster", "share")
    inp = tmp_path / "elsewhere" / "mol.inp"
    inp.parent.mkdir()
    inp.write_text("x", encoding="utf-8")

    dlg = SubmitDialog(service)
    assert dlg.current_host().id == plain.id
    dlg.prefill(files=[str(inp)], name="mol", handoff=True)

    assert dlg.current_host().id == mirror_host.id


def test_the_same_file_without_a_handoff_keeps_the_last_host(service, qapp, tmp_path):
    plain = HostProfile(id="h-plain", name="Plain")
    service.store.add_host(plain)
    service.store.set_pref("last_host_id", plain.id)
    _mirror_host(service.store, tmp_path, "Cluster", "share")
    inp = tmp_path / "elsewhere" / "mol.inp"
    inp.parent.mkdir()
    inp.write_text("x", encoding="utf-8")

    dlg = SubmitDialog(service)
    dlg.prefill(files=[str(inp)], name="mol")

    assert dlg.current_host().id == plain.id


def test_a_handoff_keeps_a_mirrored_host_the_user_already_favours(service, qapp, tmp_path):
    # Two mirrored machines: the habit decides, not this plugin's ordering.
    _first, _root = _mirror_host(service.store, tmp_path, "Alpha", "alpha")
    second, _root2 = _mirror_host(service.store, tmp_path, "Beta", "beta")
    service.store.set_pref("last_host_id", second.id)
    inp = tmp_path / "elsewhere" / "mol.inp"
    inp.parent.mkdir()
    inp.write_text("x", encoding="utf-8")

    dlg = SubmitDialog(service)
    dlg.prefill(files=[str(inp)], name="mol", handoff=True)

    assert dlg.current_host().id == second.id


def test_a_handoff_still_yields_to_a_file_that_lives_in_a_mirror(service, qapp, tmp_path):
    # The preferred host is a guess made with no file to go on; a file added
    # afterwards that really is on a host beats it, exactly as it beats the
    # last-used default.
    _preferred, _root = _mirror_host(service.store, tmp_path, "Alpha", "alpha")
    owner, owner_root = _mirror_host(service.store, tmp_path, "Beta", "beta")
    handed = tmp_path / "elsewhere" / "mol.inp"
    handed.parent.mkdir()
    handed.write_text("x", encoding="utf-8")
    owned = owner_root / "second.inp"
    owned.write_text("x", encoding="utf-8")

    dlg = SubmitDialog(service)
    dlg.prefill(files=[str(handed)], name="mol", handoff=True)
    dlg.add_files([str(owned)])

    assert dlg.current_host().id == owner.id


def test_a_handoff_with_no_mirrored_host_changes_nothing(service, qapp, tmp_path):
    plain = HostProfile(id="h-plain", name="Plain")
    other = HostProfile(id="h-other", name="Other")
    service.store.add_host(plain)
    service.store.add_host(other)
    service.store.set_pref("last_host_id", other.id)
    inp = tmp_path / "mol.inp"
    inp.write_text("x", encoding="utf-8")

    dlg = SubmitDialog(service)
    dlg.prefill(files=[str(inp)], name="mol", handoff=True)

    assert dlg.current_host().id == other.id


# --- refusing a job the machine cannot hold ---------------------------------


def _runner_host(cores=8, memory_mb=16384, detect=False):
    from job_manager.models import MODE_RUNNER, SCHEDULER_SHELL

    return HostProfile(
        id="h-ws",
        name="workstation",
        scheduler=SCHEDULER_SHELL,
        concurrency_mode=MODE_RUNNER,
        runner_cores=cores,
        runner_memory_mb=memory_mb,
        runner_detect=detect,
    )


def test_more_cores_than_the_machine_has_is_refused():
    from job_manager.models import SubmitPreset

    message = SubmitDialog._resource_overrun(
        _runner_host(), SubmitPreset(cpus_per_task=16, command_template="x")
    )
    assert "16 cores" in message and "8" in message


def test_more_memory_than_the_machine_has_is_refused():
    from job_manager.models import SubmitPreset

    message = SubmitDialog._resource_overrun(
        _runner_host(), SubmitPreset(cpus_per_task=1, memory="64G", command_template="x")
    )
    assert "64G" in message and "16G" in message


def test_exactly_the_whole_machine_is_allowed():
    from job_manager.models import SubmitPreset

    preset = SubmitPreset(cpus_per_task=8, memory="16G", command_template="x")
    assert SubmitDialog._resource_overrun(_runner_host(), preset) == ""


def test_a_real_cluster_is_never_refused():
    # The queue enforces its own limits and this plugin has no idea how big the
    # nodes are; runner_cores on such a host means nothing.
    from job_manager.models import SubmitPreset

    host = HostProfile(id="h-hpc", name="hpc", scheduler="slurm", runner_cores=8)
    preset = SubmitPreset(cpus_per_task=999, memory="999G", command_template="x")
    assert SubmitDialog._resource_overrun(host, preset) == ""


def test_a_host_that_detects_its_own_resources_is_never_refused():
    # Those numbers are only learned on the machine itself, so there is nothing
    # here to check the request against.
    from job_manager.models import SubmitPreset

    host = _runner_host(cores=0, memory_mb=0, detect=True)
    preset = SubmitPreset(cpus_per_task=999, memory="999G", command_template="x")
    assert SubmitDialog._resource_overrun(host, preset) == ""


# --- a greyed control has to say why ----------------------------------------


def _two_inputs(tmp_path):
    paths = []
    for name in ("a.inp", "b.inp"):
        p = tmp_path / name
        p.write_text("x", encoding="utf-8")
        paths.append(str(p))
    return paths


def test_the_relay_box_says_why_it_is_greyed_on_opening(service, qapp):
    # Qt shows no tooltip for a disabled widget, so a reason kept only there is
    # unreachable exactly when it is wanted -- and this box is greyed from the
    # moment the wizard opens.
    from job_manager.submit_dialog import RELAY_TITLE

    service.store.add_host(HostProfile(id="h1", name="Host1"))
    dlg = SubmitDialog(service)

    assert not dlg.box_relay.isEnabled()
    assert dlg.box_relay.title() != RELAY_TITLE
    assert "input file" in dlg.box_relay.title()


def test_a_greyed_chain_tick_is_explained_under_it(service, qapp, tmp_path):
    # Not on the label: that text is long enough that a suffix set a minimum
    # width wider than the window and clipped the whole form.
    from job_manager.submit_dialog import CHAIN_TEXT

    service.store.add_host(HostProfile(id="h1", name="Host1"))
    dlg = SubmitDialog(service)
    dlg.add_files(_two_inputs(tmp_path)[:1])

    assert not dlg.chk_chain.isEnabled()
    assert dlg.chk_chain.text() == CHAIN_TEXT
    assert dlg.lbl_chain.isVisibleTo(dlg)
    assert "greyed" in dlg.lbl_chain.text()
    assert dlg.lbl_chain.wordWrap()


def test_the_download_dependants_say_what_they_need(service, qapp, tmp_path):
    from job_manager.submit_dialog import BESIDE_INPUT_TEXT, DOWNLOAD_ALL_TEXT

    service.store.add_host(HostProfile(id="h1", name="Host1"))
    dlg = SubmitDialog(service)

    # Already off as the window opens: the reason must be there from the start.
    assert not dlg.chk_auto_download.isChecked()
    assert not dlg.chk_download_all.isEnabled()
    assert "needs automatic download" in dlg.chk_download_all.text()

    dlg.chk_auto_download.setChecked(True)
    dlg.chk_auto_download.setChecked(False)
    assert not dlg.chk_download_all.isEnabled()
    assert "needs automatic download" in dlg.chk_download_all.text()
    assert "needs automatic download" in dlg.chk_beside_input.text()

    dlg.chk_auto_download.setChecked(True)
    assert dlg.chk_download_all.text() == DOWNLOAD_ALL_TEXT
    assert dlg.chk_beside_input.text() == BESIDE_INPUT_TEXT


def test_a_tick_that_is_usable_carries_no_reason(service, qapp, tmp_path):
    # The reason has to come off again, or the label keeps an explanation for a
    # state the control is no longer in.
    from job_manager.models import Job
    from job_manager.submit_dialog import CHAIN_TEXT

    service.store.add_host(HostProfile(id="h1", name="Host1"))
    service.store.add_job(Job(id="j0", name="earlier", host_id="h1", state="RUNNING"))
    dlg = SubmitDialog(service)
    dlg.add_files(_two_inputs(tmp_path)[:1])

    assert dlg.chk_chain.isEnabled()
    assert dlg.chk_chain.text() == CHAIN_TEXT


def test_an_unticked_panel_says_it_is_waiting_to_be_ticked(service, qapp, tmp_path):
    # Qt greys the contents of a checkable group box until its title is ticked.
    # Next to a box that is genuinely disabled and captioned with a reason, that
    # reads as "not available to you" rather than "switch me on".
    from job_manager.submit_dialog import RELAY_HINT, REMOTE_HINT

    service.store.add_host(HostProfile(id="h1", name="Host1"))
    dlg = SubmitDialog(service)
    dlg.add_files(_two_inputs(tmp_path)[:1])

    assert not dlg.box_remote.isChecked()
    assert dlg.lbl_remote.text() == REMOTE_HINT
    assert dlg.box_relay.isEnabled() and not dlg.box_relay.isChecked()
    assert dlg.lbl_relay_status.text() == RELAY_HINT


def test_the_hint_goes_away_once_the_panel_is_in_use(service, qapp, tmp_path):
    from job_manager.submit_dialog import REMOTE_HINT

    service.store.add_host(HostProfile(id="h1", name="Host1"))
    dlg = SubmitDialog(service)
    dlg.add_files(_two_inputs(tmp_path)[:1])

    dlg.box_remote.setChecked(True)
    assert dlg.lbl_remote.text() != REMOTE_HINT

    dlg.box_remote.setChecked(False)
    assert dlg.lbl_remote.text() == REMOTE_HINT


def test_a_disabled_relay_box_leaves_the_reason_to_its_title(service, qapp, tmp_path):
    # Two explanations for one greyed panel -- one in the title, one inside it
    # -- would disagree the moment either changed.
    from job_manager.submit_dialog import RELAY_HINT

    service.store.add_host(HostProfile(id="h1", name="Host1"))
    dlg = SubmitDialog(service)

    assert not dlg.box_relay.isEnabled()
    assert dlg.lbl_relay_status.text() != RELAY_HINT
    assert "input file" in dlg.box_relay.title()


def test_the_relay_box_title_goes_back_to_plain_when_usable(service, qapp, tmp_path):
    from job_manager.submit_dialog import RELAY_TITLE

    service.store.add_host(HostProfile(id="h1", name="Host1"))
    dlg = SubmitDialog(service)
    dlg.add_files(_two_inputs(tmp_path)[:1])

    assert dlg.box_relay.isEnabled()
    assert dlg.box_relay.title() == RELAY_TITLE


def test_each_box_names_the_other_as_the_reason(service, qapp, tmp_path):
    from job_manager.submit_dialog import BATCH_TEXT

    service.store.add_host(HostProfile(id="h1", name="Host1"))
    dlg = SubmitDialog(service)
    dlg.add_files(_two_inputs(tmp_path))

    dlg.chk_batch.setChecked(True)
    assert not dlg.box_relay.isEnabled()
    assert "one job per file" in dlg.box_relay.title()

    dlg.chk_batch.setChecked(False)
    dlg.box_relay.setChecked(True)
    assert not dlg.chk_batch.isEnabled()
    assert "reusing another job's file" in dlg.chk_batch.text()

    dlg.box_relay.setChecked(False)
    assert dlg.chk_batch.isEnabled()
    assert dlg.chk_batch.text() == BATCH_TEXT


def test_work_already_on_the_host_explains_both(service, qapp, tmp_path):
    service.store.add_host(HostProfile(id="h1", name="Host1"))
    dlg = SubmitDialog(service)
    dlg.add_files(_two_inputs(tmp_path))

    dlg.box_remote.setChecked(True)

    assert "already on the host" in dlg.box_relay.title()
    assert "already on the host" in dlg.chk_batch.text()


# --- several profiles mirroring one share ------------------------------------


def _shared_mirror(store, tmp_path, *names):
    """Profiles of one machine -- one per queue, say -- over the same share."""
    root = tmp_path / "shared"
    root.mkdir(exist_ok=True)
    hosts = []
    for name in names:
        host = HostProfile(id=f"h-{name}", name=name, equal_path=str(root))
        store.add_host(host)
        hosts.append(host)
    return hosts, root


def _submitted_to(store, host, when):
    from job_manager.models import Job

    store.add_job(Job(id=f"j-{host.id}", host_id=host.id, name="x", submitted_at=when))


def test_a_shared_mirror_opens_on_the_machine_last_submitted_to(service, qapp, tmp_path):
    # Listed first by name, "hpc-login" used to win every time, so saving a
    # file there moved the wizard away from the queue the user had just used.
    (login, queue), root = _shared_mirror(service.store, tmp_path, "hpc-login", "hpc-queue")
    service.store.set_pref("last_host_id", queue.id)
    inp = root / "mol.inp"
    inp.write_text("x", encoding="utf-8")

    for handoff in (True, False):
        dlg = SubmitDialog(service)
        dlg.prefill(files=[str(inp)], name="mol", handoff=handoff)
        assert dlg.current_host().id == queue.id


def test_a_shared_mirror_added_by_hand_keeps_the_current_owner(service, qapp, tmp_path):
    (login, queue), root = _shared_mirror(service.store, tmp_path, "hpc-login", "hpc-queue")
    inp = root / "mol.inp"
    inp.write_text("x", encoding="utf-8")

    dlg = SubmitDialog(service)
    dlg.cmb_host.setCurrentIndex(dlg.cmb_host.findData(queue.id))
    dlg.add_files([str(inp)])

    assert dlg.current_host().id == queue.id


def test_from_another_host_a_shared_mirror_goes_to_the_most_recent(service, qapp, tmp_path):
    other = HostProfile(id="h-other", name="aaa-workstation")
    service.store.add_host(other)
    (login, queue), root = _shared_mirror(service.store, tmp_path, "hpc-login", "hpc-queue")
    _submitted_to(service.store, login, 100.0)
    _submitted_to(service.store, queue, 200.0)
    inp = root / "mol.inp"
    inp.write_text("x", encoding="utf-8")

    dlg = SubmitDialog(service)
    dlg.cmb_host.setCurrentIndex(dlg.cmb_host.findData(other.id))
    dlg.add_files([str(inp)])

    assert dlg.current_host().id == queue.id


def test_the_store_breaks_a_tie_by_preference_then_recency(temp_store, tmp_path):
    (login, queue), root = _shared_mirror(temp_store, tmp_path, "hpc-login", "hpc-queue")
    path = str(root / "mol.inp")

    # No history: list order, as before.
    assert temp_store.host_for_local_path(path).id == login.id
    _submitted_to(temp_store, queue, 50.0)
    assert temp_store.host_for_local_path(path).id == queue.id
    assert temp_store.host_for_local_path(path, prefer_id=login.id).id == login.id
    # A preference that does not own the file is ignored.
    assert temp_store.host_for_local_path(path, prefer_id="nobody").id == queue.id


def test_a_deeper_mirror_still_beats_the_last_machine(temp_store, tmp_path):
    outer = tmp_path / "mnt"
    inner = outer / "hpc"
    inner.mkdir(parents=True)
    wide = HostProfile(id="h-wide", name="wide", equal_path=str(outer))
    deep = HostProfile(id="h-deep", name="deep", equal_path=str(inner))
    temp_store.add_host(wide)
    temp_store.add_host(deep)
    _submitted_to(temp_store, wide, 999.0)

    found = temp_store.host_for_local_path(str(inner / "mol.inp"), prefer_id=wide.id)

    assert found.id == deep.id
