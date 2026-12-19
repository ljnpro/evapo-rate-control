"""Recording faults are distinct from hardware faults; all devices are fakes."""
import csv
from contextlib import contextmanager
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import server
from server import Dashboard, dump_json, read_json
from test_dashboard import SpyController, TARGETS


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.app = Dashboard(self.temp.name)
        self.device = SpyController()
        self.device.fixed_readings = [20., 20., 40., 40.]
        self.app.controller = self.device

    def tearDown(self):
        self.app.close()
        self.temp.cleanup()

    def start(self):
        self.app.start(dict(TARGETS, control_mode="hold"))
        self.path = self.app.run_path(self.app.run["id"])

    def rows(self):
        with (self.app.run_path(self.app.run["id"]) / "samples.csv").open(encoding="utf-8-sig", newline="") as stream:
            return list(csv.DictReader(stream))

    def test_metadata_replace_retries_transient_windows_lock_and_cleans_unique_temp(self):
        path = Path(self.temp.name) / "check.json"
        original = server.os.replace
        sources = []
        def locked_then_success(source, destination):
            sources.append(source)
            if len(sources) < 3:
                raise PermissionError("sharing violation")
            return original(source, destination)
        with patch("server.os.replace", side_effect=locked_then_success), patch("server.time.sleep") as pause:
            dump_json(path, {"value": 1})
        self.assertEqual(len(sources), 3)
        self.assertEqual(pause.call_count, 2)
        first = sources[0]
        with patch("server.os.replace", wraps=original) as replace:
            dump_json(path, {"value": 2})
        self.assertNotEqual(first, replace.call_args.args[0])
        self.assertEqual(read_json(path), {"value": 2})
        self.assertEqual(list(Path(self.temp.name).glob("*.tmp")), [])

    def test_own_metadata_reader_closes_before_writer_replace(self):
        path = Path(self.temp.name) / "check.json"
        dump_json(path, {"value": 1})
        original_read, original_replace = Path.read_text, server.os.replace
        reading, release, replacing = threading.Event(), threading.Event(), threading.Event()
        def slow_read(target, *args, **kwargs):
            if target == path:
                reading.set()
                release.wait(2)
            return original_read(target, *args, **kwargs)
        def replace(*args):
            replacing.set()
            return original_replace(*args)
        with patch.object(Path, "read_text", slow_read), patch("server.os.replace", side_effect=replace):
            reader = threading.Thread(target=read_json, args=(path,))
            reader.start()
            self.assertTrue(reading.wait(1))
            writer = threading.Thread(target=dump_json, args=(path, {"value": 2}))
            writer.start()
            self.assertFalse(replacing.wait(.05))
            release.set()
            reader.join(2)
            writer.join(2)
        self.assertFalse(reader.is_alive() or writer.is_alive())
        self.assertEqual(read_json(path), {"value": 2})

    def test_metadata_failure_keeps_csv_control_and_recording_then_recovers(self):
        # This fixture starts with verified long-OFF history, rather than a
        # fresh unknown device whose ordinary OFF floors are still pending.
        self.app.supervisor.invalidate_output_off_proof()
        self.app.supervisor.restore_output_off_ages({2: 3600., 3: 3600., 4: 3600.})
        self.start()
        original = server.dump_json
        def locked(path, data):
            if path.name == "run.json":
                raise PermissionError("run.json locked")
            return original(path, data)
        with patch("server.dump_json", side_effect=locked):
            self.app.poll_once()
            self.app.poll_once()
            self.assertTrue(self.app.recording)
            self.assertFalse(self.app.emergency.is_set())
            self.assertFalse(all(self.device.disabled))
            self.assertIn("pending save", self.app.storage_warning)
            self.assertEqual(len(self.rows()), len(self.app.samples))
        self.app.poll_once()
        self.assertIsNone(self.app.storage_warning)
        self.assertEqual(read_json(self.path / "run.json")["samples"], len(self.rows()))

    def test_csv_open_failure_buffers_and_export_blocks_then_recovers_exact_rows(self):
        self.start()
        original = Path.open
        def locked(path, *args, **kwargs):
            if path.name == "samples.csv" and args and args[0] == "r+b":
                raise PermissionError("CSV locked")
            return original(path, *args, **kwargs)
        with patch.object(Path, "open", locked):
            self.app.poll_once()
            self.app.poll_once()
            self.assertEqual(len(self.app._pending_samples), 2)
            self.assertFalse(self.app.emergency.is_set())
            with self.assertRaisesRegex(OSError, "buffered in memory"):
                self.app.export_json(self.app.run["id"])
        self.app.poll_once()
        self.assertEqual(len(self.app._pending_samples), 0)
        rows = self.rows()
        self.assertEqual(len(rows), len(self.app.samples))
        self.assertEqual([row["timestamp"] for row in rows], [row["timestamp"] for row in self.app.samples])
        self.assertIsNone(self.app.storage_warning)

    def test_partial_write_and_flush_failures_rollback_without_duplicates(self):
        self.start()
        original_open = Path.open
        for failure in ("partial_write", "flush"):
            with self.subTest(failure=failure):
                before = (self.path / "samples.csv").read_bytes()
                injected = False
                @contextmanager
                def open_file(path, *args, **kwargs):
                    nonlocal injected
                    with original_open(path, *args, **kwargs) as stream:
                        if path.name != "samples.csv" or not args or args[0] != "r+b":
                            yield stream
                            return
                        class Proxy:
                            def __getattr__(self, name):
                                return getattr(stream, name)
                            def write(self, payload):
                                nonlocal injected
                                if failure == "partial_write" and not injected:
                                    injected = True
                                    stream.write(payload[:len(payload)//2])
                                    raise OSError("partial write")
                                return stream.write(payload)
                            def flush(self):
                                nonlocal injected
                                stream.flush()
                                if failure == "flush" and not injected:
                                    injected = True
                                    raise OSError("flush failed")
                        yield Proxy()
                with patch.object(Path, "open", open_file), patch.object(self.app, "_activate_recovery", return_value=False):
                    self.app.poll_once()
                self.assertTrue(injected)
                self.assertEqual((self.path / "samples.csv").read_bytes(), before)
                self.assertEqual(len(self.app._pending_samples), 1)
                self.app.poll_once()
                self.assertEqual(len(self.rows()), len(self.app.samples))
                self.assertEqual(self.app._pending_samples, [])

    def test_fsync_failure_rolls_back_then_replays_once(self):
        self.start()
        before = (self.path / "samples.csv").read_bytes()
        original = server.os.fsync
        failed = False
        def fail_once(fd):
            nonlocal failed
            if not failed:
                failed = True
                raise OSError("fsync failed")
            return original(fd)
        with patch("server.os.fsync", side_effect=fail_once), patch.object(self.app, "_activate_recovery", return_value=False):
            self.app.poll_once()
        self.assertEqual((self.path / "samples.csv").read_bytes(), before)
        self.assertEqual(len(self.app._pending_samples), 1)
        self.app.poll_once()
        self.assertEqual(len(self.rows()), len(self.app.samples))

    def test_bounded_buffer_reports_loss_in_metadata(self):
        self.start()
        with patch("server.MAX_BUFFERED_SAMPLES", 2), patch.object(self.app, "_append_sample_batch", side_effect=OSError("locked")):
            for _ in range(4):
                self.app.poll_once()
        self.assertEqual(len(self.app._pending_samples), 2)
        self.assertEqual(self.app.state()["storage_lost_samples"], 2)
        self.app.poll_once()
        self.assertEqual(len(self.rows()), len(self.app.samples) - 2)
        self.assertEqual(read_json(self.path / "run.json")["storage_lost_samples"], 2)
        self.assertIn("could not be saved", self.app.storage_warning)

    def test_verified_apply_storage_failure_keeps_durable_intent_until_recovery(self):
        self.start()
        original = server.dump_json
        def locked_after_apply(path, data):
            if data.get("target_revision") == 1:
                raise PermissionError("post-apply metadata locked")
            return original(path, data)
        with patch("server.dump_json", side_effect=locked_after_apply):
            state = self.app.update_targets(dict(TARGETS, setpoints=[26., 26., 50., 50.]))
        self.assertTrue(state["recording"])
        self.assertFalse(state["safety"]["emergency_latched"])
        self.assertTrue(state["run"]["target_update_pending"]["hardware_applied"])
        self.assertEqual(read_json(self.path / "run.json")["target_update_pending"]["status"], "pending")
        self.app.poll_once()
        self.assertNotIn("target_update_pending", self.app.run)
        self.assertEqual(read_json(self.path / "run.json")["target_revision"], 1)

    def test_stopped_run_export_warning_retries_and_clears_after_recovery(self):
        self.start()
        original = server.dump_json
        def locked_export(path, data):
            if path.name == "export.json":
                raise PermissionError("export locked")
            return original(path, data)
        with patch("server.dump_json", side_effect=locked_export):
            self.app.stop(False)
            self.assertTrue(self.app._export_pending)
            with self.assertRaisesRegex(OSError, "JSON export is pending"):
                self.app.ensure_run_saved(self.app.run["id"])
        self.app.poll_once()
        self.assertFalse(self.app._export_pending)
        self.assertIsNone(self.app.storage_warning)
        self.assertTrue((self.app.run_path(self.app.run["id"]) / "export.json").exists())

    def test_override_requires_fresh_safe_readback_and_never_enables(self):
        self.start()
        self.app.stop()
        before = list(self.device.writes)
        self.app.stop_confirmed = False
        state = self.app.override_stop_lock()
        self.assertFalse(state["safety"]["emergency_latched"])
        self.assertTrue(state["safety"]["stop_confirmed"])
        self.assertEqual(self.device.writes, before)
        self.assertFalse(state["recording"])
        self.assertFalse(state["control_running"])

    def test_override_cannot_bypass_output_or_communication_fault(self):
        self.app.emergency.set()
        for failure in ("output", "communication"):
            with self.subTest(failure=failure):
                self.device.bad_sensor = failure == "sensor"
                self.device.disabled = [failure != "output"] * 4
                original = self.device.read_snapshot
                with patch.object(self.device, "read_snapshot", side_effect=OSError("USB removed") if failure == "communication" else original):
                    with self.assertRaises((ValueError, RuntimeError, OSError)):
                        self.app.override_stop_lock()
                self.assertTrue(self.app.emergency.is_set())

    def test_new_stop_intent_supersedes_inflight_override(self):
        self.app.emergency.set()
        entered, release = threading.Event(), threading.Event()
        original = self.device.read_snapshot
        def blocked_read():
            entered.set()
            release.wait(2)
            return original()
        errors = []
        def override():
            try:
                self.app.override_stop_lock()
            except ValueError as exc:
                errors.append(str(exc))
        with patch.object(self.device, "read_snapshot", side_effect=blocked_read):
            worker = threading.Thread(target=override)
            worker.start()
            self.assertTrue(entered.wait(1))
            self.app.latch_stop(True)
            release.set()
            worker.join(2)
        self.assertTrue(self.app.emergency.is_set())
        self.assertTrue(any("newer stop" in error for error in errors))


if __name__ == "__main__":
    unittest.main()
