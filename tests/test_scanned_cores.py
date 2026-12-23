"""The cores an input asks for, shared between Tasks and CPUs per task.

Every queue multiplies the two. The scan wrote the input's cores into CPUs per
task whatever Tasks held, so eight cores next to a preset's eight tasks were
requested as 64 -- and with one task, SLURM gave ORCA's own mpirun one slot.
"""

from __future__ import annotations

import os
import unittest
from unittest.mock import Mock, patch

import pytest

pytest.importorskip("PySide6.QtWidgets", reason="PySide6 is not installed")

from job_manager.input_scan import format_memory  # noqa: E402
from job_manager.schedulers import get_scheduler  # noqa: E402
from job_manager.schedulers.base import requested_cores  # noqa: E402
from job_manager.submit_dialog import SubmitDialog  # noqa: E402

from .fakes import make_host, make_preset  # noqa: E402
from .test_service import ServiceTestCase  # noqa: E402

ORCA = "! B3LYP\n%pal nprocs {cores} end\n%maxcore 1000\n* xyz 0 1\nH 0 0 0\n*\n"
GAUSSIAN = "%nprocshared={cores}\n%mem=8GB\n# B3LYP/6-31G(d)\n\nt\n\n0 1\nH 0 0 0\n\n"


class ScannedCores(ServiceTestCase):
    scheduler = "pbs"

    def setUp(self):
        super().setUp()
        self.host.scheduler = self.scheduler

    def dialog(self, preset=None):
        dialog = SubmitDialog(self.service)
        self.addCleanup(dialog.deleteLater)
        if preset is not None:
            dialog._apply_preset(preset)
        return dialog

    def input(self, text, cores, name="mol.inp"):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text.format(cores=cores))
        return path

    def request(self, dialog):
        return dialog.spin_ntasks.value(), dialog.spin_cpus.value()


class TestWithTasksInThePreset(ScannedCores):
    def test_matching_tasks_are_not_multiplied(self):
        dialog = self.dialog(make_preset(ntasks=8, cpus_per_task=1))
        dialog.add_files([self.input(ORCA, 8)])

        preset = dialog.collect_preset()
        self.assertEqual(requested_cores(preset), 8)
        lines = get_scheduler("pbs").directives("job", preset, "job.log")
        self.assertIn("#PBS -l nodes=1:ppn=8", lines)

    def test_nwchem_memory_is_multiplied_by_the_processes(self):
        text = "start h2o\nmemory total 4000 mb\ngeometry\nend\ntask scf\n"
        path = self.input(text, 0, "mol.nw")
        dialog = self.dialog(make_preset(ntasks=8, cpus_per_task=1))
        dialog.add_files([path])
        self.assertEqual(dialog.collect_preset().memory, format_memory(32000))
        dialog.spin_ntasks.setValue(2)
        self.assertEqual(dialog.collect_preset().memory, format_memory(8000))

    def test_the_cores_are_shared_among_the_tasks(self):
        dialog = self.dialog(make_preset(ntasks=2, cpus_per_task=1))
        dialog.add_files([self.input(GAUSSIAN, 8, "mol.gjf")])
        self.assertEqual(self.request(dialog), (2, 4))
        self.assertIn("8 cores as 2 tasks with 4 CPUs each", dialog.lbl_scanned.text())

    def test_cores_the_tasks_cannot_share_are_rounded_up_and_said_so(self):
        dialog = self.dialog(make_preset(ntasks=4, cpus_per_task=1, command_template="run"))
        dialog.add_files([self.input(ORCA, 6)])

        self.assertEqual(self.request(dialog), (4, 2))
        self.assertIn("4 tasks cannot share 6 core(s) evenly", dialog.lbl_scanned.text())
        self.assertIn("8 are requested", dialog.lbl_scanned.text())
        with (
            patch("job_manager.submit_dialog.QMessageBox.warning") as warning,
            patch.object(self.service, "submit") as submit,
        ):
            dialog._submit()
        warning.assert_not_called()
        submit.assert_called_once()

        dialog.spin_ntasks.setValue(6)
        self.assertEqual(self.request(dialog), (6, 1))
        self.assertNotIn("evenly", dialog.lbl_scanned.text())

    def test_tasks_changed_after_the_file_share_its_cores(self):
        dialog = self.dialog()
        dialog.add_files([self.input(ORCA, 8)])
        self.assertEqual(self.request(dialog), (1, 8))

        dialog.spin_ntasks.setValue(8)

        self.assertEqual(self.request(dialog), (8, 1))

    def test_tasks_that_never_divide_do_not_keep_the_old_cpus(self):
        dialog = self.dialog()
        dialog.add_files([self.input(ORCA, 8)])
        dialog.spin_ntasks.setValue(12)
        self.assertEqual(self.request(dialog), (12, 1))

    def test_a_resubmitted_job_keeps_its_own_numbers(self):
        dialog = self.dialog()
        dialog.prefill(
            files=[self.input(ORCA, 8)], preset={"ntasks": 2, "cpus_per_task": 2, "name": "x"}
        )
        self.assertEqual(self.request(dialog), (2, 2))
        dialog.spin_ntasks.setValue(3)
        self.assertEqual(self.request(dialog), (3, 2))

    def test_each_file_of_a_batch_is_shared_on_its_own(self):
        dialog = self.dialog(make_preset(ntasks=2, cpus_per_task=1))
        files = [self.input(ORCA, 4, "a.inp"), self.input(ORCA, 8, "b.inp")]
        dialog.add_files(files)
        with patch.object(self.service, "submit", Mock()) as submit:
            dialog._submit_batch(self.host, dialog.collect_preset(), files)
        sent = [call.args[1] for call in submit.call_args_list]
        self.assertEqual([(p.ntasks, p.cpus_per_task) for p in sent], [(2, 2), (2, 4)])

    def test_a_batch_file_the_tasks_cannot_share_is_named(self):
        dialog = self.dialog(make_preset(ntasks=4, cpus_per_task=1))
        files = [self.input(ORCA, 4, "a.inp"), self.input(ORCA, 6, "b.inp")]
        dialog.add_files(files)
        said = []
        self.service.message.connect(said.append)
        with patch.object(self.service, "submit", Mock()) as submit:
            dialog._submit_batch(self.host, dialog.collect_preset(), files)
        sent = [call.args[1] for call in submit.call_args_list]
        self.assertEqual([(p.ntasks, p.cpus_per_task) for p in sent], [(4, 1), (4, 2)])
        self.assertEqual(len(said), 1)
        self.assertIn("b.inp: 4 tasks cannot share 6 core(s)", said[0])


class TestOrcaOnSlurm(ScannedCores):
    scheduler = "slurm"

    def test_the_cores_are_requested_as_tasks(self):
        dialog = self.dialog()
        dialog.add_files([self.input(ORCA, 8)])

        lines = get_scheduler("slurm").directives("job", dialog.collect_preset(), "job.log")
        self.assertIn("#SBATCH --ntasks=8", lines)
        self.assertFalse([line for line in lines if "--cpus-per-task" in line], lines)

    def test_gaussian_threads_stay_one_task(self):
        dialog = self.dialog()
        dialog.add_files([self.input(GAUSSIAN, 8, "mol.gjf")])
        self.assertEqual(self.request(dialog), (1, 8))

    def test_tasks_typed_by_hand_are_kept(self):
        dialog = self.dialog()
        dialog.add_files([self.input(ORCA, 8)])
        dialog.spin_ntasks.setValue(1)
        self.assertEqual(self.request(dialog), (1, 8))

    def test_an_input_that_states_nothing_gets_the_presets_numbers_back(self):
        dialog = self.dialog(make_preset(ntasks=2, cpus_per_task=3))
        dialog._apply_scanned_resources(self.input(ORCA, 8))
        self.assertEqual(self.request(dialog), (8, 1))
        dialog._apply_scanned_resources(self.input("1\n\nH 0 0 0\n", 0, "mol.xyz"))
        self.assertEqual(self.request(dialog), (2, 3))

    def test_another_host_gets_its_own_form_of_the_request(self):
        # A Job Server refuses more than one task, and the helper queue's
        # request reads better as CPUs.
        self.store.add_host(make_host(id="plain", name="workstation", scheduler="shell"))
        dialog = self.dialog()
        dialog.cmb_host.setCurrentIndex(dialog.cmb_host.findData(self.host.id))
        dialog.add_files([self.input(ORCA, 8)])
        self.assertEqual(self.request(dialog), (8, 1))

        dialog.cmb_host.setCurrentIndex(dialog.cmb_host.findData("plain"))
        self.assertEqual(self.request(dialog), (1, 8))
        dialog.cmb_host.setCurrentIndex(dialog.cmb_host.findData(self.host.id))
        self.assertEqual(self.request(dialog), (8, 1))

    def test_a_batch(self):
        dialog = self.dialog()
        files = [self.input(ORCA, 4, "a.inp"), self.input(GAUSSIAN, 8, "b.gjf")]
        dialog.add_files(files)
        with patch.object(self.service, "submit", Mock()) as submit:
            dialog._submit_batch(self.host, dialog.collect_preset(), files)
        sent = [call.args[1] for call in submit.call_args_list]
        self.assertEqual([(p.ntasks, p.cpus_per_task) for p in sent], [(4, 1), (1, 8)])


del ScannedCores

if __name__ == "__main__":
    unittest.main()
