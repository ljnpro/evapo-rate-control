"""External status-file recovery only: temporary files, no native app or COM.

Faults are injected at actual Path.read_text calls, not at read_status or the
JSON helper. A replacement status is written as real JSON during the failure.
"""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "control_targets_status_reads", ROOT / "tools" / "control-targets.py")
cli = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cli)


class StatusReadRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name) / "runs"
        self.data.mkdir()
        self.run_id = "20261102-092654-cb1c53"
        self.instance = "65f50746aaaaaaaaaaaaaaaaaaaaaaaa"
        self.run_path = self.data / self.run_id / "run.json"
        self.write_run(self.run_id)
        self.status_path = self.data / "control-targets-status.json"
        self.status = dict(
            schema=1, interface="local-targets-v1", updated_at=cli.utc_now(),
            instance_id=self.instance, pid=16144, run_id=self.run_id,
            target_revision=0, stop_intent_revision=0, metadata_path=str(self.run_path),
            connected=True, recording=True, control_running=True,
            stop_locked=False, stop_confirmed=False, readback_verified=True,
            operation="experiment", supported_actions=["start", "stop", "apply_targets"],
            targets=dict(temperature=None, humidity=5.0))
        self.write_status()

    def write_run(self, run_id, revision=0):
        path = self.data / run_id / "run.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(dict(
            id=run_id, target_revision=revision, setpoints=[None, None, 5.0, 5.0],
            status="recording", control_algorithm="synthetic-file-contract")), encoding="utf-8")
        return path

    def write_status(self, **changes):
        self.status.update(changes)
        self.status_path.write_text(json.dumps(self.status), encoding="utf-8")

    @contextmanager
    def metadata_fault(self, fault, *, attempts=1, on_first=None):
        original = Path.read_text
        reads = []

        def read(path, *args, **kwargs):
            if path == self.run_path:
                reads.append(path)
                if len(reads) == 1 and on_first is not None:
                    on_first()
                if attempts is None or len(reads) <= attempts:
                    if isinstance(fault, BaseException):
                        raise fault
                    return fault  # Actual malformed JSON reaches json.loads.
            return original(path, *args, **kwargs)

        with patch.object(Path, "read_text", read):
            yield reads

    def assert_no_command(self):
        self.assertFalse((self.data / "control-targets.json").exists())
        self.assertFalse((self.data / "control_commands").exists())

    def test_transient_access_missing_and_malformed_metadata_recover(self):
        for fault in (PermissionError("synthetic sharing violation"),
                      FileNotFoundError("synthetic atomic-replacement window"),
                      '{"id":'):
            with self.subTest(fault=repr(fault)):
                began = time.monotonic()
                with self.metadata_fault(fault) as reads:
                    result = cli.read_status(self.data)
                self.assertGreaterEqual(len(reads), 2)
                self.assertLess(time.monotonic() - began, .75)
                self.assertTrue(result["interface_available"])
                self.assertEqual(result["run_id"], self.run_id)
                self.assertEqual(result["saved_run"]["run_id"], self.run_id)
                self.assert_no_command()

    def test_persistent_access_failure_is_bounded_diagnostic_and_no_publish(self):
        began = time.monotonic()
        with self.metadata_fault(PermissionError("synthetic last access denial"), attempts=None) as reads:
            with patch.object(cli, "atomic_json") as publish:
                with self.assertRaises(cli.TargetCommandError) as raised:
                    cli.submit(self.data, dict(humidity=5.0), run_id=self.run_id)
                publish.assert_not_called()
        message = str(raised.exception)
        self.assertGreaterEqual(len(reads), 2)
        self.assertLess(time.monotonic() - began, .75)
        self.assertIn("run.json", message)
        self.assertIn("PermissionError", message)
        self.assertIn("synthetic last access denial", message)
        self.assert_no_command()

    def test_persistent_malformed_metadata_reports_parse_failure(self):
        with self.metadata_fault('{"id":', attempts=None):
            with self.assertRaises(cli.TargetCommandError) as raised:
                cli.read_status(self.data)
        self.assertIn("run.json", str(raised.exception))
        self.assertIn("JSONDecodeError", str(raised.exception))
        self.assert_no_command()

    def test_instance_run_revision_and_stop_are_reread_after_failure(self):
        replacement_id = "20261102-093000-abcdef"
        replacement_path = self.write_run(replacement_id, revision=7)
        replacement_instance = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"

        def change():
            self.write_status(instance_id=replacement_instance, pid=22,
                              run_id=replacement_id, metadata_path=str(replacement_path),
                              target_revision=7, stop_intent_revision=3,
                              stop_locked=True, recording=False, control_running=False)

        with self.metadata_fault(PermissionError("temporary access"), on_first=change):
            result = cli.read_status(self.data)
        for key in ("instance_id", "pid", "run_id", "target_revision", "stop_intent_revision",
                    "stop_locked", "recording", "control_running"):
            self.assertEqual(result[key], self.status[key], key)
        self.assertEqual(result["saved_run"]["run_id"], replacement_id)
        self.assert_no_command()

    def test_guard_change_after_successful_metadata_read_is_not_cached(self):
        original = Path.read_text
        changed = False

        def read(path, *args, **kwargs):
            nonlocal changed
            text = original(path, *args, **kwargs)
            if path == self.run_path and not changed:
                changed = True
                self.write_status(stop_locked=True, stop_intent_revision=1,
                                  recording=False, control_running=False, stop_confirmed=True)
            return text

        with patch.object(Path, "read_text", read):
            with patch.object(cli, "atomic_json") as publish:
                with self.assertRaises(cli.TargetCommandError):
                    cli.submit(self.data, dict(humidity=5.0), run_id=self.run_id)
                publish.assert_not_called()
        self.assertTrue(changed)
        self.assert_no_command()

    def test_persistent_status_read_error_keeps_legacy_fallback_non_authoritative(self):
        original = Path.read_text

        def read(path, *args, **kwargs):
            if path == self.status_path:
                raise PermissionError("synthetic discovery access denial")
            return original(path, *args, **kwargs)

        with patch.object(Path, "read_text", read):
            result = cli.read_status(self.data)
            self.assertFalse(result["interface_available"])
            diagnostic = str(result.get("discovery_read_error", ""))
            self.assertIn("control-targets-status.json", diagnostic)
            self.assertIn("PermissionError", diagnostic)
            self.assertIn("synthetic discovery access denial", diagnostic)
            with patch.object(cli, "atomic_json") as publish:
                with self.assertRaises(cli.TargetCommandError):
                    cli.submit(self.data, dict(humidity=5.0), run_id=self.run_id)
                publish.assert_not_called()
        self.assert_no_command()

    def test_changed_target_revision_rejects_original_guard_without_write(self):
        def change():
            self.write_status(target_revision=1)

        with self.metadata_fault(FileNotFoundError("temporary missing"), on_first=change):
            with patch.object(cli, "atomic_json") as publish:
                with self.assertRaises(cli.TargetCommandError):
                    cli.submit(self.data, dict(humidity=5.0), run_id=self.run_id, revision=0)
                publish.assert_not_called()
        self.assert_no_command()

    def test_changed_run_rejects_original_guard_without_write(self):
        replacement_id = "20261102-093000-abcdef"
        replacement_path = self.write_run(replacement_id)

        def change():
            self.write_status(run_id=replacement_id, metadata_path=str(replacement_path))

        with self.metadata_fault('{"id":', on_first=change):
            with patch.object(cli, "atomic_json") as publish:
                with self.assertRaises(cli.TargetCommandError):
                    cli.submit(self.data, dict(humidity=5.0), run_id=self.run_id)
                publish.assert_not_called()
        self.assert_no_command()

    def test_stop_latched_during_retry_rejects_target_edit_without_write(self):
        def change():
            self.write_status(stop_locked=True, stop_intent_revision=1,
                              recording=False, control_running=False, stop_confirmed=True)

        with self.metadata_fault(PermissionError("temporary access"), on_first=change):
            with patch.object(cli, "atomic_json") as publish:
                with self.assertRaises(cli.TargetCommandError):
                    cli.submit(self.data, dict(humidity=5.0), run_id=self.run_id)
                publish.assert_not_called()
        self.assert_no_command()

    def test_status_that_becomes_stale_during_retry_cannot_authorize_command(self):
        def change():
            stale = datetime.now(timezone.utc) - timedelta(seconds=20)
            self.write_status(updated_at=stale.isoformat())

        with self.metadata_fault(PermissionError("temporary access"), on_first=change):
            with patch.object(cli, "atomic_json") as publish:
                with self.assertRaises(cli.TargetCommandError):
                    cli.submit(self.data, dict(humidity=5.0), run_id=self.run_id)
                publish.assert_not_called()
        self.assert_no_command()


if __name__ == "__main__":
    unittest.main()
