"""Tests for shareable ``.pmejhst`` host bundles and HostsDialog import/export."""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    from PySide6.QtWidgets import QApplication, QDialog

    _HAS_QT = True
except ImportError:
    _HAS_QT = False

from job_manager.host_share import (
    FORMAT_NAME,
    FORMAT_VERSION,
    PRIVATE_HOST_FIELDS,
    collect_prompts,
    dump_host_bundle,
    export_host_bundle,
    load_host_bundle,
    resolve_host_bundle,
)
from job_manager.models import (
    BACKEND_OPENSSH,
    SCHEDULER_SGE,
    HostProfile,
    SubmitPreset,
)
from job_manager.store import JobStore


def _ensure_app():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


class TestHostShareLogic(unittest.TestCase):
    def _sample_host(self) -> HostProfile:
        return HostProfile(
            name="TSUBAME 4.0",
            hostname="tsubame",
            username="user01",
            backend=BACKEND_OPENSSH,
            scheduler=SCHEDULER_SGE,
            remote_root="~/work",
            submit_options="-g group01",
            monitor_usage=False,
            poll_interval=180,
            key_path="/home/user/.ssh/id_ed25519",
            equal_path="/mnt/tsubame",
            server_id="srv-1",
            server_key_path="/secret/key",
            server_ca_file="/secret/ca.pem",
        )

    def test_export_strips_private_fields_and_bundles_presets(self):
        host = self._sample_host()
        preset = SubmitPreset(
            host_id=host.id,
            name="TSUBAME cpu_4",
            walltime="1:00:00",
            extra_directives=["#$ -l cpu_4=1"],
            command_template="$(which orca) {input} > {stem}.out",
        )
        bundle = export_host_bundle(
            host,
            [preset],
            include_presets=True,
            default_preset_id=preset.id,
            ask_fields=["username"],
            description="Shared TSUBAME 4.0 profile",
        )
        self.assertEqual(bundle["format"], FORMAT_NAME)
        self.assertEqual(bundle["format_version"], FORMAT_VERSION)
        self.assertEqual(bundle["description"], "Shared TSUBAME 4.0 profile")
        for field_name in PRIVATE_HOST_FIELDS:
            self.assertNotIn(field_name, bundle["host"])
        self.assertEqual(bundle["host"]["username"], "{{ASK}}")
        self.assertEqual(bundle["host"]["submit_options"], "-g group01")
        self.assertEqual(len(bundle["presets"]), 1)
        self.assertEqual(bundle["default_preset"], "TSUBAME cpu_4")
        self.assertNotIn("id", bundle["presets"][0])
        self.assertNotIn("host_id", bundle["presets"][0])

    def test_blank_fields_do_not_prompt_and_shell_or_command_tags_are_untouched(self):
        bundle = {
            "format": FORMAT_NAME,
            "format_version": FORMAT_VERSION,
            "host": {
                "name": "TSUBAME 4.0",
                "hostname": "tsubame",
                "username": "",
                "scheduler": "sge",
                "remote_root": "~/work",
                "login_commands": ["export FOO=$USER", "echo $HOME"],
            },
            "presets": [
                {
                    "name": "ORCA",
                    "command_template": "$(which orca) {input} > {stem}.out",
                    "memory": "",
                }
            ],
        }
        self.assertEqual(collect_prompts(bundle), [])
        resolved = resolve_host_bundle(bundle)
        self.assertEqual(resolved.host.username, "")
        self.assertEqual(resolved.host.login_commands, ["export FOO=$USER", "echo $HOME"])
        self.assertEqual(resolved.presets[0].command_template, "$(which orca) {input} > {stem}.out")

    def test_named_ask_deduplicates_across_host_and_presets_with_default(self):
        bundle = {
            "format": FORMAT_NAME,
            "format_version": FORMAT_VERSION,
            "host": {
                "name": "TSUBAME 4.0",
                "hostname": "tsubame",
                "username": "{{ASK}}",
                "scheduler": "sge",
                "remote_root": "/gs/bs/{{ASK:TSUBAME group}}/{{ASK:User ID}}/jobs",
                "submit_options": "-g {{ASK:TSUBAME group|tga-default}}",
                "key_path": "/should/be/ignored",
            },
            "presets": [
                {
                    "name": "CPU 4",
                    "walltime": "{{ASK:Walltime|1:00:00}}",
                    "extra_directives": ["#$ -l cpu_4=1"],
                    "pre_commands": ["echo group={{ASK:TSUBAME group}}"],
                }
            ],
            "default_preset": "CPU 4",
        }
        prompts = collect_prompts(bundle)
        self.assertEqual(
            [(p.label, p.default) for p in prompts],
            [
                ("Username", ""),
                ("TSUBAME group", "tga-default"),
                ("User ID", ""),
                ("Walltime", "1:00:00"),
            ],
        )
        answers = {
            prompts[0].key: "user01",
            prompts[1].key: "group01",
            prompts[2].key: "user01",
            prompts[3].key: "2:00:00",
        }
        resolved = resolve_host_bundle(bundle, answers, existing_names=["TSUBAME 4.0"])
        self.assertEqual(resolved.host.name, "TSUBAME 4.0 (2)")
        self.assertEqual(resolved.host.username, "user01")
        self.assertEqual(resolved.host.remote_root, "/gs/bs/group01/user01/jobs")
        self.assertEqual(resolved.host.submit_options, "-g group01")
        self.assertEqual(resolved.host.key_path, "")
        self.assertEqual(len(resolved.presets), 1)
        self.assertEqual(resolved.presets[0].host_id, resolved.host.id)
        self.assertEqual(resolved.presets[0].walltime, "2:00:00")
        self.assertEqual(resolved.presets[0].pre_commands, ["echo group=group01"])
        self.assertEqual(resolved.default_preset_id, resolved.presets[0].id)

    def test_bundled_isct_tsubame_example_is_valid_and_prompts_once(self):
        example = (
            Path(__file__).resolve().parent.parent / "docs" / "examples" / "isct-tsubame.pmejhst"
        )
        bundle = load_host_bundle(example.read_text(encoding="utf-8"))
        prompts = collect_prompts(bundle)
        self.assertEqual([p.label for p in prompts], ["TSUBAME group"])
        resolved = resolve_host_bundle(bundle, {prompts[0].key: "tga-example"})
        self.assertEqual(resolved.host.scheduler, SCHEDULER_SGE)
        self.assertFalse(resolved.host.monitor_usage)
        self.assertEqual(resolved.host.poll_interval, 180)
        self.assertEqual(resolved.host.username, "")
        self.assertEqual(len(resolved.presets), 2)
        cpu_preset = [p for p in resolved.presets if p.name == "TSUBAME cpu_4 (1h)"][0]
        self.assertEqual(cpu_preset.submit_options, "-g tga-example")
        self.assertEqual(resolved.default_preset_id, cpu_preset.id)

    def test_load_host_bundle_validation_errors(self):
        with self.assertRaises(ValueError):
            load_host_bundle("not json")
        with self.assertRaises(ValueError):
            load_host_bundle("[]")
        with self.assertRaises(ValueError):
            load_host_bundle(json.dumps({"format": "other", "host": {}}))
        with self.assertRaises(ValueError):
            load_host_bundle(json.dumps({"format": FORMAT_NAME, "format_version": 99, "host": {}}))
        with self.assertRaises(ValueError):
            load_host_bundle(json.dumps({"format": FORMAT_NAME, "format_version": 1}))


@unittest.skipUnless(_HAS_QT, "PySide6 is not installed")
class TestHostsDialogShareUI(unittest.TestCase):
    def setUp(self):
        from job_manager.hosts_dialog import HostsDialog
        from job_manager.service import JobService

        _ensure_app()
        self.tmp = tempfile.mkdtemp(prefix="jm_host_share_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.store = JobStore(self.tmp)
        self.service = JobService(self.store)
        self.addCleanup(self.service.shutdown)
        self.host = self.store.add_host(
            HostProfile(
                name="TSUBAME 4.0",
                hostname="tsubame",
                username="user01",
                backend=BACKEND_OPENSSH,
                scheduler=SCHEDULER_SGE,
                remote_root="~/work",
                submit_options="-g group01",
                monitor_usage=False,
                poll_interval=180,
            )
        )
        self.preset = self.store.add_preset(
            SubmitPreset(
                host_id=self.host.id,
                name="TSUBAME trial",
                walltime="00:02:00",
                extra_directives=["#$ -l cpu_4=1"],
                command_template="echo hello",
            )
        )
        self.store.set_default_preset(self.host.id, self.preset.id)
        self.dialog = HostsDialog(self.service)
        self.addCleanup(self.dialog.deleteLater)

    def test_export_and_import_roundtrip_with_ask_prompt(self):
        from job_manager.host_share_dialog import HostExportDialog, HostImportPromptDialog

        out_path = Path(self.tmp) / "tsubame.pmejhst"

        def fake_export_exec(dlg: HostExportDialog):
            dlg.txt_description.setText("Lab TSUBAME template")
            dlg._ask_checks["username"].setChecked(True)
            dlg._ask_checks["submit_options"].setChecked(True)
            return QDialog.DialogCode.Accepted

        with (
            patch.object(HostExportDialog, "exec", fake_export_exec),
            patch(
                "job_manager.hosts_dialog.QFileDialog.getSaveFileName",
                return_value=(str(out_path), ""),
            ),
        ):
            self.dialog._export_host()

        self.assertTrue(out_path.exists())
        bundle = load_host_bundle(out_path.read_text(encoding="utf-8"))
        self.assertEqual(bundle["host"]["username"], "{{ASK}}")
        self.assertEqual(bundle["host"]["submit_options"], "{{ASK}}")
        self.assertEqual(len(bundle["presets"]), 1)

        def fake_import_exec(dlg: HostImportPromptDialog):
            for key, edit in dlg._inputs.items():
                if "username" in key:
                    edit.setText("newuser")
                elif "submit_options" in key:
                    edit.setText("-g tga-new")
            return QDialog.DialogCode.Accepted

        with (
            patch(
                "job_manager.hosts_dialog.QFileDialog.getOpenFileName",
                return_value=(str(out_path), ""),
            ),
            patch.object(HostImportPromptDialog, "exec", fake_import_exec),
        ):
            self.dialog._import_host()

        hosts = self.store.host_list()
        self.assertEqual(len(hosts), 2)
        imported = [h for h in hosts if h.id != self.host.id][0]
        self.assertEqual(imported.name, "TSUBAME 4.0 (2)")
        self.assertEqual(imported.username, "newuser")
        self.assertEqual(imported.submit_options, "-g tga-new")
        self.assertFalse(imported.monitor_usage)
        self.assertEqual(imported.poll_interval, 180)
        imported_presets = self.store.presets_for_host(imported.id)
        self.assertEqual(len(imported_presets), 1)
        self.assertEqual(imported_presets[0].name, "TSUBAME trial")
        self.assertEqual(self.store.default_preset_id(imported.id), imported_presets[0].id)

    def test_import_cancel_at_prompt_leaves_store_unchanged(self):
        from job_manager.host_share_dialog import HostImportPromptDialog

        out_path = Path(self.tmp) / "ask.pmejhst"
        bundle = export_host_bundle(self.host, ask_fields=["username"])
        out_path.write_text(dump_host_bundle(bundle), encoding="utf-8")

        with (
            patch(
                "job_manager.hosts_dialog.QFileDialog.getOpenFileName",
                return_value=(str(out_path), ""),
            ),
            patch.object(
                HostImportPromptDialog,
                "exec",
                return_value=QDialog.DialogCode.Rejected,
            ),
        ):
            self.dialog._import_host()

        self.assertEqual(len(self.store.host_list()), 1)


if __name__ == "__main__":
    unittest.main()
