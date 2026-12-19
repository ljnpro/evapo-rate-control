"""Fallback recording uses complete verified history and no physical device."""
import csv
from contextlib import contextmanager
from pathlib import Path
import tempfile
import sys
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import server
from server import Dashboard, read_json
from test_dashboard import SpyController, TARGETS


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.primary = Path(self.temp.name) / "runs"
        self.backup = Path(self.temp.name) / "recovery"
        self.app = Dashboard(self.primary, recovery_dir=self.backup)
        self.device = SpyController()
        self.device.fixed_readings = [20., 20., 40., 40.]
        self.app.controller = self.device

    def tearDown(self):
        self.app.close()
        self.temp.cleanup()

    def start(self):
        self.app.start(dict(TARGETS, control_mode="hold"))
        self.app.poll_once()
        self.run_id = self.app.run["id"]

    def rows(self, directory=None):
        directory = directory or self.app.run_path(self.run_id)
        with (directory / "samples.csv").open(encoding="utf-8-sig", newline="") as stream:
            return list(csv.DictReader(stream))

    def assert_running_saved(self):
        self.assertTrue(self.app.recording)
        self.assertTrue(self.app.control_owned)
        self.assertFalse(self.app.emergency.is_set())
        self.assertEqual(len(self.rows()), len(self.app.samples))
        self.assertEqual([row["timestamp"] for row in self.rows()], [row["timestamp"] for row in self.app.samples])
        self.assertEqual(self.app._pending_samples, [])
        self.assertIsNone(self.app.storage_warning)

    def test_metadata_failure_moves_complete_history_and_target_changes_without_flapping(self):
        self.start()
        self.app.update_targets(dict(TARGETS, setpoints=[26., 26., 50., 50.]))
        original = server.dump_json
        def locked(path, data):
            if path.is_relative_to(self.primary) and path.name == "run.json":
                raise PermissionError("primary metadata locked")
            return original(path, data)
        with patch("server.dump_json", side_effect=locked):
            self.app.poll_once()
        primary_bytes = (self.primary / self.run_id / "samples.csv").read_bytes()
        self.assertEqual(self.app.run_path(self.run_id), self.backup / self.run_id)
        self.assertTrue(self.app.state()["storage_using_backup"])
        self.app.poll_once()
        self.assertEqual((self.primary / self.run_id / "samples.csv").read_bytes(), primary_bytes)
        self.assert_running_saved()
        result = self.app.export_json(self.run_id)
        self.assertEqual([item["revision"] for item in result["metadata"]["target_history"]], [0, 1])
        self.assertTrue(result["metadata"]["storage_using_backup"])

    def test_csv_failure_moves_prefix_and_pending_rows_without_duplicates(self):
        self.start()
        prefix = (self.primary / self.run_id / "samples.csv").read_bytes()
        original = Path.open
        def locked(path, *args, **kwargs):
            if path.is_relative_to(self.primary) and path.name == "samples.csv" and args and args[0] == "r+b":
                raise PermissionError("primary CSV locked")
            return original(path, *args, **kwargs)
        with patch.object(Path, "open", locked):
            self.app.poll_once()
        self.assert_running_saved()
        self.assertEqual((self.primary / self.run_id / "samples.csv").read_bytes(), prefix)
        self.assertTrue((self.backup / self.run_id / "samples.csv").read_bytes().startswith(prefix))
        self.app._verify_recovery(self.backup / self.run_id)

    def test_restart_discovers_backup_without_primary_manifest_and_exports_latest_csv(self):
        self.test_csv_failure_moves_prefix_and_pending_rows_without_duplicates()
        self.app.poll_once()
        self.app.stop(False)
        expected = len(self.rows())
        (self.primary / self.run_id / "run.json").unlink()
        reopened = Dashboard(self.primary, recovery_dir=self.backup)
        try:
            self.assertEqual([run["id"] for run in reopened.runs()], [self.run_id])
            self.assertEqual(reopened.run_path(self.run_id), self.backup / self.run_id)
            self.assertEqual(len(reopened.export_json(self.run_id)["samples"]), expected)
        finally:
            reopened.close()

    def test_failed_copy_never_publishes_backup_or_loses_memory_rows(self):
        self.start()
        original = Path.open
        def locked(path, *args, **kwargs):
            if path.is_relative_to(self.primary) and path.name == "samples.csv" and args and args[0] == "r+b":
                raise PermissionError("primary locked")
            return original(path, *args, **kwargs)
        def partial(source, target, **kwargs):
            target.write(source.read(17))
            raise OSError("backup device full")
        with patch.object(Path, "open", locked), patch("server.shutil.copyfileobj", side_effect=partial):
            self.app.poll_once()
        self.assertFalse(self.app.state()["storage_using_backup"])
        self.assertEqual(len(self.app._pending_samples), 1)
        self.assertTrue(self.app.recording)
        self.assertFalse(self.app.emergency.is_set())
        self.assertFalse((self.backup / self.run_id).exists())
        self.assertEqual(list(self.backup.glob("*.pending")), [])
        self.app.poll_once()
        self.assert_running_saved()

    def test_both_csv_locations_unavailable_keep_control_and_ram_then_recover(self):
        self.start()
        with patch.object(self.app, "_append_sample_batch", side_effect=PermissionError("all storage locked")):
            self.app.poll_once()
            self.app.poll_once()
        self.assertEqual(len(self.app._pending_samples), 2)
        self.assertFalse(self.app.state()["storage_using_backup"])
        self.assertTrue(self.app.recording)
        self.assertFalse(self.app.emergency.is_set())
        self.assertIn("memory", self.app.storage_warning)
        self.app.poll_once()
        self.assert_running_saved()

    def test_failed_partial_append_and_failed_rollback_recover_exact_durable_prefix(self):
        self.start()
        original_open = Path.open
        @contextmanager
        def damaged_primary(path, *args, **kwargs):
            with original_open(path, *args, **kwargs) as stream:
                if not path.is_relative_to(self.primary) or path.name != "samples.csv" or not args or args[0] != "r+b":
                    yield stream
                    return
                class Proxy:
                    def __getattr__(self, name):
                        return getattr(stream, name)
                    def write(self, payload):
                        stream.write(payload[:len(payload)//2])
                        raise OSError("partial device write")
                    def truncate(self, *args):
                        raise PermissionError("rollback denied")
                yield Proxy()
        with patch.object(Path, "open", damaged_primary):
            self.app.poll_once()
        self.assertTrue(self.app.state()["storage_using_backup"])
        self.assertEqual(self.app.state()["storage_lost_samples"], 0)
        self.assert_running_saved()
        self.app.poll_once()
        self.assert_running_saved()

    def test_initial_primary_directory_failure_is_durable_in_backup_before_sp_writes(self):
        original_mkdir, original_sp = Path.mkdir, self.device.set_setpoint
        def locked(path, *args, **kwargs):
            if path.parent == self.primary:
                raise PermissionError("primary root readonly")
            return original_mkdir(path, *args, **kwargs)
        def write(channel, value):
            directories = list(self.backup.glob("*/recovery.json"))
            self.assertEqual(len(directories), 1)
            self.app._verify_recovery(directories[0].parent)
            return original_sp(channel, value)
        with patch.object(Path, "mkdir", locked), patch.object(self.device, "set_setpoint", side_effect=write):
            self.app.start(dict(TARGETS, control_mode="hold"))
        self.run_id = self.app.run["id"]
        self.assert_running_saved()
        self.assertTrue(self.app.state()["storage_using_backup"])

    def test_apply_intent_falls_back_durably_before_any_new_sp_write(self):
        self.start()
        original_dump, original_sp = server.dump_json, self.device.set_setpoint
        def locked(path, data):
            if path.is_relative_to(self.primary) and data.get("target_update_pending", {}).get("status") == "pending":
                raise PermissionError("primary intent locked")
            return original_dump(path, data)
        def write(channel, value):
            metadata = read_json(self.app.run_path(self.run_id) / "run.json")
            self.assertEqual(metadata["target_update_pending"]["status"], "pending")
            self.assertTrue(metadata["storage_using_backup"])
            return original_sp(channel, value)
        with patch("server.dump_json", side_effect=locked), patch.object(self.device, "set_setpoint", side_effect=write):
            self.app.update_targets(dict(TARGETS, setpoints=[26., 26., 50., 50.]))
        self.assert_running_saved()
        self.assertEqual(self.app.run["target_revision"], 1)
        self.assertNotIn("target_update_pending", self.app.run)

    def test_both_intent_stores_fail_rejects_edit_without_touching_active_outputs(self):
        # This fixture starts with verified long-OFF history, rather than a
        # fresh unknown device whose ordinary OFF floors are still pending.
        self.app.supervisor.invalidate_output_off_proof()
        self.app.supervisor.restore_output_off_ages({2: 3600., 3: 3600., 4: 3600.})
        self.start()
        self.assertEqual(self.device.disabled, [True, False, True, False])
        writes = list(self.device.writes)
        original_targets = list(self.app.run["setpoints"])
        original_interlock = self.app.supervisor.snapshot()
        original_dump = server.dump_json
        def locked_intent(path, data):
            if data.get("target_update_pending", {}).get("status") == "pending":
                raise PermissionError("both intent locations unavailable")
            return original_dump(path, data)
        with patch("server.dump_json", side_effect=locked_intent):
            result = self.app.update_targets(dict(TARGETS, setpoints=[26., 26., 50., 50.]))
        self.assertIn("Target change not applied", result["target_update_rejected"])
        self.assertEqual(self.device.writes, writes)
        self.assertEqual(self.device.disabled, [True, False, True, False])
        self.assertEqual(self.app.run["setpoints"], original_targets)
        self.assertEqual(self.app.run["target_revision"], 0)
        self.assertEqual(self.app.supervisor.snapshot(), original_interlock)
        self.assertTrue(self.app.recording)
        self.assertTrue(self.app.control_owned)
        self.assertFalse(self.app.emergency.is_set())
        self.assertTrue(self.app.run["target_update_pending"]["not_applied"])
        self.assertTrue(self.app._metadata_dirty)
        self.assertIn("previous targets remain active", self.app.storage_warning)
        self.app.poll_once()
        failed = read_json(self.app.run_path(self.run_id) / "run.json")["target_update_pending"]
        self.assertEqual(failed["status"], "failed")
        self.assertFalse(failed["hardware_applied"])
        retried = self.app.update_targets(dict(TARGETS, setpoints=[26., 26., 50., 50.]))
        self.assertEqual(retried["run"]["target_revision"], 1)
        self.assertNotIn("target_update_pending", retried["run"])
        self.assertNotIn("targetintent", self.app._storage_issues)
        self.assertTrue(retried["recording"])
        self.assertFalse(retried["safety"]["emergency_latched"])

    def test_concurrent_state_sampling_real_file_io_and_primary_failure_stress(self):
        self.start()
        done, fail_primary = threading.Event(), threading.Event()
        errors, snapshots = [], []
        original = server.os.replace
        def locked(source, destination):
            if fail_primary.is_set() and Path(destination).is_relative_to(self.primary):
                raise PermissionError("simulated Windows sharing lock")
            return original(source, destination)
        def read_states():
            try:
                while not done.is_set():
                    snapshots.append(self.app.state())
                    time.sleep(.001)
            except Exception as exc:
                errors.append(exc)
        reader = threading.Thread(target=read_states)
        reader.start()
        try:
            with patch("server.os.replace", side_effect=locked):
                for index in range(80):
                    if index == 25:
                        self.app.update_targets(dict(TARGETS, setpoints=[26., 26., 50., 50.]))
                    if index == 40:
                        fail_primary.set()
                    if index == 55:
                        self.app.update_targets(dict(TARGETS, setpoints=[27., 27., 50., 50.]))
                    self.app.poll_once()
        finally:
            done.set()
            reader.join(3)
        self.assertEqual(errors, [])
        self.assertGreater(len(snapshots), 1)
        self.assert_running_saved()
        self.assertTrue(self.app.state()["storage_using_backup"])
        self.assertEqual([int(row["target_revision"]) for row in self.rows()], [row["target_revision"] for row in self.app.samples])
        self.assertEqual(len(self.app.runs()), 1)


if __name__ == "__main__":
    unittest.main()
