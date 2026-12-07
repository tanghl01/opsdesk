import json
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from sqlite3 import DatabaseError, connect
from subprocess import CalledProcessError
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

from triage.deploy import READY_MARKER, STAGING_MARKER, Deployment, verify_backup
from triage.release import ROOT, package, read_package, release_wheels
from triage.release_archive import DATA_CONTRACT, MANIFEST, digest
from triage.release_bootstrap import select_interpreter
from triage.release_probe import stored_evidence


class DeploymentBackupTests(unittest.TestCase):
    def test_inventory_keeps_unfinished_and_incomplete_backups_visible_and_lists_latest_first(self):
        with tempfile.TemporaryDirectory() as folder:
            deploy = Deployment(Path(folder), Path(folder), 9417)
            root = deploy.root / "backups"
            root.mkdir()

            def backup(key, created, *, include_events, enrollment_absent):
                directory = root / (key * 32)
                directory.mkdir()
                events = directory / "incidents.sqlite3"
                if include_events:
                    events.write_bytes(b"inventory reads metadata, not SQLite")
                databases = {"events": {"file": events.name, "sha256": "0" * 64}}
                if not enrollment_absent:
                    databases["enrollments"] = {"file": "enrollments.sqlite3", "sha256": "1" * 64}
                (directory / "backup.json").write_text(json.dumps({
                    "activation": directory.name, "created": created, "operation": "backup",
                    "databases": databases, "absent_databases": ["enrollments"] if enrollment_absent else [],
                }), encoding="utf-8")

            backup("a", 100, include_events=True, enrollment_absent=True)
            backup("b", 200, include_events=False, enrollment_absent=False)
            (root / ("c" * 32)).mkdir()
            (root / "unrelated").mkdir()
            with (patch.object(deploy, "inspect_lock") as lock,
                  patch("triage.deploy.root_owned_directory", side_effect=Path.is_dir),
                  patch("triage.deploy.verify_snapshot") as verify):
                lock.return_value.__enter__.return_value = True
                report = deploy.backup_inventory(3)
                latest = deploy.backup_inventory(1)
                verify.assert_not_called()
            self.assertTrue(report["operation_running"])
            self.assertEqual(report["total"], 3)
            self.assertEqual([item["status"] for item in report["items"]], ["receipt_missing", "incomplete", "files_present"])
            self.assertEqual(report["items"][1]["databases"]["events"]["status"], "missing")
            self.assertEqual(report["items"][2]["databases"]["enrollments"]["status"], "absent_at_backup")
            self.assertEqual(latest["items"], report["items"][:1])

    def test_verify_backup_distinguishes_absent_database_from_missing_or_invalid_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            events = root / "incidents.sqlite3"
            with closing(connect(events)) as db:
                db.executescript("CREATE TABLE runs(id); CREATE TABLE inquiry_checkpoint(id); CREATE TABLE flow_event(id);")
                db.execute("INSERT INTO runs VALUES (1)")
                db.commit()
            receipt = root / "backup.json"
            document = {"data_contract": DATA_CONTRACT, "operation": "backup", "absent_databases": ["enrollments"],
                        "databases": {"events": {"file": events.name, "sha256": digest(events)}}}

            def inspect():
                receipt.write_text(json.dumps(document), encoding="utf-8")
                return verify_backup(receipt)

            archived = inspect()
            self.assertEqual(archived["status"], "verified")
            self.assertEqual(archived["databases"]["events"]["rows"]["runs"], 1)
            self.assertEqual(archived["databases"]["enrollments"]["status"], "absent_at_backup")
            document.pop("absent_databases")
            self.assertEqual(inspect()["databases"]["enrollments"]["status"], "not_recorded")

            document["absent_databases"] = []
            document["databases"]["enrollments"] = {"file": "enrollments.sqlite3", "sha256": "0" * 64}
            document["databases"]["events"]["sha256"] = "0" * 64
            failed = inspect()
            self.assertEqual(failed["status"], "incomplete")
            self.assertEqual(failed["databases"]["events"]["status"], "invalid")
            self.assertEqual(failed["databases"]["enrollments"]["status"], "missing")
            self.assertEqual({file.name for file in root.iterdir()}, {"incidents.sqlite3", "backup.json"})

    def test_backup_restores_running_service_and_keeps_version_links(self):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            (state / "incidents.sqlite3").touch()
            deploy = Deployment(state / "install", state, 9417)
            slot = "rc6--aaaabbbbcccc"
            stages = []
            with (patch.object(deploy, "link", side_effect=lambda name: slot if name == "current" else None),
                  patch.object(deploy, "release", return_value={"version": "rc6"}),
                  patch.object(deploy, "managed_service_active", return_value=True),
                  patch.object(deploy, "capture", side_effect=lambda _: stages.append("capture") or state),
                  patch.object(deploy, "set_link") as update_link,
                  patch.object(deploy, "wait_ready", side_effect=lambda *_: stages.append("ready")),
                  patch("triage.deploy.replace_json", side_effect=lambda _, record: stages.append(record["phase"])),
                  patch("triage.deploy.systemctl", side_effect=stages.append)):
                result = deploy.backup()
            self.assertEqual(stages, ["prepared", "stop", "capture", "backup_captured", "start", "ready", "committed"])
            self.assertEqual(result["backup"], str(state / "backup.json"))
            update_link.assert_not_called()

    def test_database_failure_during_backup_invokes_service_recovery(self):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            (state / "incidents.sqlite3").touch()
            deploy = Deployment(state / "install", state, 9417)
            with (patch.object(deploy, "link", return_value="rc6--aaaabbbbcccc"),
                  patch.object(deploy, "release", return_value={"version": "rc6"}),
                  patch.object(deploy, "managed_service_active", return_value=True),
                  patch.object(deploy, "capture", side_effect=DatabaseError("invalid snapshot")),
                  patch.object(deploy, "recover") as recover,
                  patch("triage.deploy.replace_json"), patch("triage.deploy.systemctl")):
                with self.assertRaisesRegex(RuntimeError, "已恢复备份前的服务状态"):
                    deploy.backup()
            recover.assert_called_once_with()


class DeploymentStageTests(unittest.TestCase):
    def test_interrupted_stage_can_be_rebuilt_using_the_same_package(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            archive = root / "candidate.zip"
            archive.write_bytes(b"candidate test input")
            checksum = digest(archive)
            slot = "rc7--" + checksum[:12]
            deploy = Deployment(root, root / "state", 9417)
            target = deploy.slots / slot
            manifest = {"version": "rc7", "runtime": ["linux", 3, 12], "architecture": "x86_64",
                        "data_contract": DATA_CONTRACT, "files": {"start.sh": "test", "triage/release_bootstrap.py": "test"}}

            def unpack(_archive, into=None):
                if into:
                    (into / MANIFEST).write_text(json.dumps(manifest), encoding="utf-8")
                return manifest

            stop = CalledProcessError(1, ["sh", "./start.sh", "setup"])
            with (patch("triage.deploy.read_package", side_effect=unpack),
                  patch("triage.deploy.platform.machine", return_value="x86_64"),
                  patch("triage.deploy.root_owned_directory", side_effect=Path.is_dir),
                  patch("triage.deploy.sync_directory"),
                  patch.object(deploy, "release"),
                  patch("triage.deploy.subprocess.run", side_effect=[stop, None]) as setup):
                with self.assertRaises(CalledProcessError):
                    deploy.stage_verified(archive, checksum, 7)
                self.assertTrue((target / STAGING_MARKER).is_file())
                self.assertFalse((target / READY_MARKER).exists())
                (target / "partial-install").touch()
                result = deploy.stage_verified(archive, checksum, 7)
                deploy.stage_verified(archive, checksum, 7)
            self.assertTrue(result["recreated_incomplete"])
            self.assertFalse((target / "partial-install").exists())
            self.assertFalse((target / STAGING_MARKER).exists())
            self.assertTrue((target / READY_MARKER).is_file())
            self.assertEqual(setup.call_count, 2)
            self.assertEqual(setup.call_args.kwargs["pass_fds"], (7,))

    def test_unmarked_or_referenced_slot_is_not_removed(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            deploy = Deployment(root, root / "state", 9417)
            slot = "rc7--0123456789ab"
            checksum = "0123456789ab" + "0" * 52
            target = deploy.slots / slot
            target.mkdir(parents=True)
            with (patch("triage.deploy.root_owned_directory", side_effect=Path.is_dir),
                  patch("triage.deploy.shutil.rmtree") as remove):
                with self.assertRaisesRegex(ValueError, "来源未确认"):
                    deploy.discard_incomplete_slot(slot, checksum)
                (target / STAGING_MARKER).write_text(json.dumps({"package_sha256": checksum}), encoding="utf-8")
                with patch.object(deploy, "link", return_value=slot):
                    with self.assertRaisesRegex(ValueError, "被当前版本引用"):
                        deploy.discard_incomplete_slot(slot, checksum)
                remove.assert_not_called()


class DeploymentStatusTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "linux", "The deployment lock uses Linux flock.")
    def test_status_remains_readable_while_an_operation_holds_the_lock(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "deployment"
            deploy = Deployment(root, Path(folder) / "state", 9417)
            slot = "rc8--aaaabbbbcccc"
            with patch("triage.deploy.service_state", side_effect=RuntimeError("systemd unavailable")):
                before = deploy.inspect_status()
            self.assertFalse(root.exists())
            self.assertFalse(before["deployment_operation_running"])
            self.assertEqual(before["readiness"]["status"], "no_active_release")
            with (patch("triage.deploy.root_owned_directory", side_effect=Path.is_dir),
                  patch.object(deploy, "link", side_effect=lambda name: slot if name == "current" else None),
                  patch.object(deploy, "release", return_value={"version": "rc8"}),
                  patch.object(deploy, "current_record", return_value={"phase": "switching", "from": "older", "to": slot}),
                  patch.object(deploy, "check_pid"),
                  patch.object(deploy, "read_health", side_effect=lambda: {
                      "status": "ready", "release": "rc8", "mode": "team", "schema": 0}),
                  patch("triage.deploy.service_state", return_value={"ActiveState": "active", "MainPID": "123"})):
                with deploy.locked():
                    live = deploy.inspect_status()
                    self.assertTrue(live["activation_pending"])
                    self.assertTrue(live["deployment_operation_running"])
                    self.assertEqual(live["readiness"]["status"], "deployment_in_progress")
                    self.assertEqual(live["observed_readiness"]["release"], "rc8")
                    self.assertEqual(live["next_action"], "wait_for_operation")
                interrupted = deploy.inspect_status()
                self.assertFalse(interrupted["deployment_operation_running"])
                self.assertEqual(interrupted["readiness"]["status"], "activation_incomplete")
                self.assertEqual(interrupted["next_action"], "recover")

    def test_status_distinguishes_running_version_boot_state_and_pending_activation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            deploy = Deployment(root, root / "state", 9417)
            slot = "rc8--aaaabbbbcccc"
            with (patch.object(deploy, "link", side_effect=lambda name: slot if name == "current" else None),
                  patch.object(deploy, "release", return_value={"version": "rc8"}) as release,
                  patch.object(deploy, "current_record", return_value={"phase": "committed"}) as activation,
                  patch.object(deploy, "check_pid") as process,
                  patch.object(deploy, "read_health", side_effect=lambda: {"status": "ready", "release": "rc7", "mode": "team", "schema": 0}) as health,
                  patch("triage.deploy.service_state", return_value={"ActiveState": "active", "MainPID": "123",
                                                                    "UnitFileState": "enabled-runtime"}) as unit):
                wrong = deploy.status()
                self.assertEqual(wrong["readiness"]["status"], "release_mismatch")
                self.assertEqual(wrong["expected_release"], "rc8")
                self.assertEqual(wrong["boot"], {"state": "enabled-runtime", "enabled": False})
                process.assert_called_once_with("123", slot)
                health.side_effect = lambda: {"status": "ready", "release": "rc8", "mode": "team", "schema": 0}
                unit.return_value["UnitFileState"] = "enabled"
                activation.return_value = {"phase": "switching"}
                interrupted = deploy.status()
                self.assertTrue(interrupted["activation_pending"])
                self.assertEqual(interrupted["readiness"]["status"], "activation_incomplete")
                activation.return_value = {"phase": "committed"}
                self.assertEqual(deploy.status()["readiness"]["status"], "ready")
                release.return_value["readiness_endpoint"] = "/readyz"
                self.assertEqual(deploy.status()["readiness"]["status"], "readiness_probe_mismatch")
                health.side_effect = lambda: {"status": "ready", "release": "rc8", "mode": "team", "schema": 0,
                                              "probe": "/readyz", "queue": "idle"}
                self.assertEqual(deploy.status()["readiness"]["status"], "ready")


class ReleaseTests(unittest.TestCase):
    def test_rehearsal_compares_saved_evidence_when_ui_adds_fields_to_old_reports(self):
        saved = {"one": {"evidence": [{"id": "O:1", "current": 9}]}, "two": {"evidence": [{"id": "V:http_502", "current": 1}]}}
        store = SimpleNamespace(get_run=saved.get)
        event = {"result_id": "one", "verification_id": "two", "investigation": saved["one"],
                 "verification": {"evidence": [{**saved["two"]["evidence"][0], "incident_samples": 35}]}}
        self.assertEqual(stored_evidence(store, event)["verification"], saved["two"]["evidence"])
        event["verification"]["evidence"][0]["current"] = 2
        with self.assertRaisesRegex(ValueError, "faithfully display"):
            stored_evidence(store, event)

    def test_package_contains_locked_dependencies_and_rejects_damaged_files(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            path = folder / "opsdesk.zip"
            report = package(ROOT, path, "test-release")
            manifest = read_package(path)
            self.assertEqual(report["version"], manifest["version"])
            self.assertEqual(manifest["readiness_endpoint"], "/readyz")
            self.assertIn("requirements.lock.txt", manifest["files"])
            self.assertIn("triage/web.py", manifest["files"])
            self.assertIn("observability/start.ps1", manifest["files"])
            self.assertIn("observability/provisioning/datasources/prometheus.yml", manifest["files"])
            self.assertNotIn("open-opencode.ps1", manifest["files"])
            self.assertFalse(any(name.startswith("observability/provisioning/alerting/") for name in manifest["files"]))
            self.assertFalse(any(name.startswith((".local/", ".venv/", ".env")) for name in manifest["files"]))
            self.assertFalse(any(name.endswith((".sqlite3", ".pyc")) for name in manifest["files"]))
            self.assertTrue(any(name.startswith("opsdesk-ui/dist/assets/") and name.endswith(".js") for name in manifest["files"]))
            target = folder / "modified.zip"
            with ZipFile(path) as original, ZipFile(target, "w") as modified:
                for info in original.infolist():
                    data = original.read(info)
                    modified.writestr(info, data + b"!" if info.filename == "README.md" else data)
            with self.assertRaisesRegex(ValueError, "文件校验不符"):
                read_package(target)
            with self.assertRaises(FileExistsError):
                package(ROOT, path, "different-label")
            self.assertEqual(read_package(path)["version"], "test-release")

    def test_unpack_rejects_paths_outside_the_release_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            archive = folder / "paths.zip"
            with ZipFile(archive, "w") as package_file:
                package_file.writestr("../outside.txt", "not a release member")
            with self.assertRaisesRegex(ValueError, "无效文件路径"):
                read_package(archive, folder / "target")
            self.assertFalse((folder / "outside.txt").exists())

    def test_explicit_build_is_served_and_missing_linked_asset_prevents_release(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            built = folder / "separate-build"
            assets = built / "assets"
            assets.mkdir(parents=True)
            (built / "index.html").write_text(
                '<script src="/opsdesk/assets/new.js" type="module"></script>'
                '<link href="/opsdesk/assets/new.css" rel="stylesheet">', encoding="utf-8")
            (assets / "new.js").write_text("export const release = 'test';", encoding="utf-8")
            archive = folder / "candidate.zip"
            with self.assertRaisesRegex(ValueError, "new.css"):
                package(ROOT, archive, "explicit-build", frontend=built)
            self.assertFalse(archive.exists())
            (assets / "new.css").write_text("body { margin: 0; }", encoding="utf-8")
            package(ROOT, archive, "explicit-build", frontend=built)
            manifest = read_package(archive)
            packed_assets = {name for name in manifest["files"] if name.startswith("opsdesk-ui/dist/assets/")}
            self.assertEqual(packed_assets, {"opsdesk-ui/dist/assets/new.js", "opsdesk-ui/dist/assets/new.css"})

    def test_incompatible_explicit_interpreter_is_rejected(self):
        with (patch.dict("os.environ", {"OPSDESK_PYTHON": "python-3.11.exe"}),
              patch("triage.release_bootstrap.interpreter_runtime", return_value=["win32", 3, 11])):
            with self.assertRaisesRegex(ValueError, "OPSDESK_PYTHON"):
                select_interpreter(["win32", 3, 12])

    def test_offline_package_requires_every_compatible_locked_wheel(self):
        with tempfile.TemporaryDirectory() as directory:
            wheelhouse = Path(directory)
            lock = b"example-project==1.2.3\n"
            (wheelhouse / "example_project-1.2.4-py3-none-any.whl").write_bytes(b"wrong version")
            with self.assertRaisesRegex(ValueError, "example-project"):
                list(release_wheels(wheelhouse, lock))
            selected = "example_project-1.2.3-py3-none-any.whl"
            (wheelhouse / selected).write_bytes(b"locked version")
            self.assertEqual(list(release_wheels(wheelhouse, lock)), [("wheels/" + selected, b"locked version")])
