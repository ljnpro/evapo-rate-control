"""Local target commands use fake controllers and temporary directories only."""
import contextlib
import copy
from datetime import datetime, timezone, timedelta
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
from control_commands import TargetCommandInbox, TargetCommandError, atomic_json, utc_now
from server import Dashboard, dump_json
from test_dashboard import SpyController

spec = importlib.util.spec_from_file_location("control_targets_cli", ROOT / "tools" / "control-targets.py")
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)


class TargetCommandTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data = Path(self.temp.name) / "runs"
        self.app = Dashboard(self.data)
        self.device = SpyController()
        self.device.fixed_readings = [30., 30., 50., 50.]
        self.app.controller = self.device
        self.app._accept(self.device.read_snapshot())
        self.app.start(dict(setpoints=[40., 40., 70., 70.], control_engine="software", control_mode="hold"))
        self.app.poll_once()
        self.device.writes.clear()
        self.counter = 0

    def tearDown(self):
        self.app.close()
        self.temp.cleanup()

    def command(self, targets=None, **overrides):
        self.counter += 1
        command = dict(schema=1, command_id=f"test-{self.counter}", action="apply_targets",
            run_id=self.app.run["id"], expected_target_revision=self.app.run["target_revision"],
            created_at=utc_now(), targets={"humidity": 65.} if targets is None else targets)
        command.update(overrides)
        atomic_json(self.data / "control-targets.json", command)
        return command

    def apply(self):
        with self.app.operations:
            return self.app.target_commands.poll(self.app)

    def lifecycle(self, action, **overrides):
        self.counter += 1
        command = dict(schema=1, command_id=f"lifecycle-{self.counter}", action=action,
            created_at=utc_now(), instance_id=self.app.target_commands.instance_id)
        if action == "stop":
            command["run_id"] = self.app.run["id"]
        else:
            command["expected_stop_intent_revision"] = self.app.stop_intent_revision
        if action == "start":
            command.update(targets=dict(temperature=40., humidity=60.), control_mode="hold", control_engine="software")
        command.update(overrides)
        atomic_json(self.data / "control-targets.json", command)
        return command

    def test_explicit_stop_clear_start_sequence_uses_existing_guarded_paths(self):
        previous_run = self.app.run["id"]
        self.lifecycle("stop")
        stopped = self.apply()
        self.assertTrue(stopped["ok"])
        self.assertTrue(stopped["stop_locked"])
        self.assertTrue(stopped["stop_confirmed"])
        self.assertFalse(self.app.recording)
        self.assertEqual(self.app.run["status"], "stopped")
        self.assertTrue(all(self.device.disabled))
        self.assertTrue((self.data / previous_run / "export.json").exists())
        self.device.writes.clear()
        self.lifecycle("clear_stop_lock")
        original_read = self.device.read_snapshot
        with patch.object(self.device, "read_snapshot", wraps=original_read) as fresh_read:
            cleared = self.apply()
        self.assertTrue(cleared["ok"])
        self.assertFalse(cleared["stop_locked"])
        self.assertGreaterEqual(fresh_read.call_count, 1)
        self.assertEqual(self.device.writes, [])
        self.assertFalse(self.app.recording)  # Clearing never starts anything.
        command = self.lifecycle("start", targets={"temperature": 42.})
        started = self.apply()
        self.assertTrue(started["ok"])
        self.assertNotEqual(started["run_id"], previous_run)
        self.assertEqual(started["targets"], dict(temperature=42., humidity=None))
        self.assertEqual(self.app.run["control_mode"], "hold")
        self.assertEqual(self.app.run["control_engine"], "software")
        self.assertEqual(self.app.run["operation"], "experiment")
        self.assertEqual(self.app.run["start_command_id"], command["command_id"])
        self.app.poll_once()
        self.assertTrue(self.device.disabled[0])
        self.assertFalse(any(kind == "out" and channel == 1 and value is False
                             for kind, channel, value in self.device.writes))
        before = list(self.device.writes)
        atomic_json(self.data / "control-targets.json", command)
        self.app.target_commands.signature = None
        self.assertFalse(self.apply()["ok"])
        self.assertEqual(self.device.writes, before)

    def test_lifecycle_rejects_active_wrong_instance_old_run_and_locked_start(self):
        for action, overrides in (("start", {}), ("clear_stop_lock", {}),
                ("stop", {"run_id": "20200101-000000-aaaaaa"}),
                ("stop", {"instance_id": "0" * 32})):
            with self.subTest(action=action, overrides=overrides):
                self.lifecycle(action, **overrides)
                self.assertFalse(self.apply()["ok"])
                self.assertTrue(self.app.recording)
                self.assertEqual(self.device.writes, [])
        self.app.stop(False)
        self.device.writes.clear()
        self.lifecycle("start")
        self.assertFalse(self.apply()["ok"])
        self.assertEqual(self.device.writes, [])
        self.assertTrue(self.app.emergency.is_set())

    def test_clear_rejects_enabled_or_unreadable_outputs_without_writes(self):
        self.app.stop(False)
        self.device.writes.clear()
        for unreadable in (False, True):
            with self.subTest(unreadable=unreadable):
                self.device.disabled = [True, True, unreadable, True]
                self.lifecycle("clear_stop_lock")
                original = self.device.read_snapshot
                with patch.object(self.device, "read_snapshot", side_effect=OSError("USB removed") if unreadable else original):
                    self.assertFalse(self.apply()["ok"])
                self.assertTrue(self.app.emergency.is_set())
                self.assertFalse(self.app.recording)
                self.assertEqual(self.device.writes, [])

    def test_queued_clear_and_start_cannot_cross_new_user_stop_generation(self):
        self.app.stop(False)
        for action in ("clear_stop_lock", "start"):
            with self.subTest(action=action):
                self.app.override_stop_lock()
                self.device.writes.clear()
                self.lifecycle(action)
                self.app.latch_stop(True)
                result = self.apply()
                self.assertFalse(result["ok"])
                self.assertIn("newer stop", result["message"])
                self.assertTrue(self.app.emergency.is_set())
                self.assertFalse(self.app.recording)
                self.assertEqual(self.device.writes, [])

    def test_new_stop_between_dispatch_and_entry_supersedes_clear_and_start(self):
        self.app.stop(False)
        for action, method in (("clear_stop_lock", "override_stop_lock"), ("start", "start")):
            with self.subTest(action=action):
                self.app.override_stop_lock()
                self.device.writes.clear()
                self.lifecycle(action)
                original = getattr(self.app, method)
                def raced(*args, **kwargs):
                    self.app.latch_stop(True)
                    return original(*args, **kwargs)
                with patch.object(self.app, method, side_effect=raced):
                    result = self.apply()
                self.assertFalse(result["ok"])
                self.assertIn("newer stop", result["message"])
                self.assertTrue(self.app.emergency.is_set())
                self.assertEqual(self.device.writes, [])

    def test_manual_stop_during_clear_readback_keeps_lock_latched(self):
        self.app.stop(False)
        self.device.writes.clear()
        self.lifecycle("clear_stop_lock")
        original = self.device.read_snapshot
        def stopped_read():
            result = original()
            self.app.latch_stop(True)
            return result
        with patch.object(self.device, "read_snapshot", side_effect=stopped_read):
            result = self.apply()
        self.assertFalse(result["ok"])
        self.assertIn("newer stop", result["message"])
        self.assertTrue(self.app.emergency.is_set())
        self.assertEqual(self.device.writes, [])

    def test_lifecycle_receipt_storage_failure_does_not_stop_active_experiment(self):
        self.lifecycle("stop")
        original = self.app.target_commands.write_json
        def failed_claim(path, value):
            if value.get("status") == "received":
                raise OSError("Receipt disk unavailable")
            return original(path, value)
        with patch.object(self.app.target_commands, "write_json", side_effect=failed_claim):
            self.assertFalse(self.apply()["ok"])
        self.assertTrue(self.app.recording)
        self.assertFalse(self.app.emergency.is_set())
        self.assertEqual(self.device.writes, [])

    def test_cli_lifecycle_sequence_is_explicit_and_acknowledged(self):
        finished = threading.Event()
        def worker():
            while not finished.wait(.01):
                with self.app.operations:
                    self.app.target_commands.poll(self.app)
        thread = threading.Thread(target=worker)
        thread.start()
        try:
            for arguments in (("--stop",), ("--clear-stop-lock",),
                              ("--start", "--temperature", "40", "--humidity", "off")):
                with contextlib.redirect_stdout(io.StringIO()) as captured:
                    code = cli.main(["--data-dir", str(self.data), "--wait", "3", *arguments])
                self.assertEqual(code, 0, captured.getvalue())
                self.assertTrue(json.loads(captured.getvalue())["ok"])
                if arguments == ("--clear-stop-lock",):
                    self.assertFalse(self.app.recording)
        finally:
            finished.set()
            thread.join(3)
        self.assertTrue(self.app.recording)
        self.assertEqual(self.app.run["setpoints"], [40., 40., None, None])

    def test_apply_changes_only_selected_pair_and_records_revision_and_command(self):
        heating_was_disabled = self.device.disabled[1]
        command = self.command()
        result = self.apply()
        self.assertTrue(result["ok"])
        self.assertEqual(result["targets"], dict(temperature=40., humidity=65.))
        self.assertEqual(result["target_revision"], 1)
        self.assertEqual(self.device.disabled[1], heating_was_disabled)
        self.assertTrue(all(channel in (3, 4) for _, channel, _ in self.device.writes))
        self.assertTrue(self.app.recording)
        self.assertFalse(self.app.emergency.is_set())
        revision = self.app.run["target_history"][-1]
        self.assertEqual(revision["command_id"], command["command_id"])
        self.assertEqual(revision["setpoints"], [40., 40., 65., 65.])
        saved = json.loads((self.data / self.app.run["id"] / "run.json").read_text())
        self.assertEqual(saved["target_history"][-1]["command_id"], command["command_id"])

    def test_remove_one_or_both_targets_and_noop_keep_recording(self):
        for targets, expected, revision in (({"humidity": None}, [40., 40., None, None], 1),
                ({"temperature": None}, [None] * 4, 2), ({"humidity": None}, [None] * 4, 2)):
            self.command(targets)
            result = self.apply()
            self.assertTrue(result["ok"])
            self.assertEqual(self.app.run["setpoints"], expected)
            self.assertEqual(result["target_revision"], revision)
            self.assertTrue(self.app.recording)
        self.assertEqual(result["status"], "noop")

    def test_stale_old_run_revision_and_malformed_commands_do_not_write_outputs(self):
        stale = (datetime.now(timezone.utc) - timedelta(seconds=31)).isoformat()
        future = (datetime.now(timezone.utc) + timedelta(seconds=10)).isoformat()
        cases = [dict(created_at=stale), dict(created_at=future), dict(run_id="20200101-000000-aaaaaa"),
                 dict(expected_target_revision=9), dict(expected_target_revision=True), dict(schema=2),
                 dict(action="force_on"), dict(targets={"channel": 1}), dict(targets={"humidity": float("inf")}),
                 dict(targets={"humidity": True}), dict(created_at="2026-10-31T12:00:00+08:00")]
        for changes in cases:
            with self.subTest(changes=changes):
                if changes.get("targets", {}).get("humidity") == float("inf"):
                    command = self.command()
                    command.update(changes)
                    (self.data / "control-targets.json").write_text(json.dumps(command), encoding="utf-8")
                else:
                    self.command(**changes)
                result = self.apply()
                self.assertFalse(result["ok"])
                self.assertTrue(self.app.recording)
                self.assertFalse(self.app.emergency.is_set())
                self.assertEqual(self.device.writes, [])
                self.assertEqual(self.app.run["target_revision"], 0)
        (self.data / "control-targets.json").write_text("{broken", encoding="utf-8")
        self.assertFalse(self.apply()["ok"])
        self.assertEqual(self.device.writes, [])

    def test_stopped_or_locked_run_rejects_without_actuation(self):
        self.app.emergency.set()
        self.command()
        self.assertFalse(self.apply()["ok"])
        self.assertEqual(self.device.writes, [])
        self.app.stop(False)
        self.device.writes.clear()
        self.command()
        self.assertFalse(self.apply()["ok"])
        self.assertEqual(self.device.writes, [])

    def test_replay_blocked_from_memory_and_durable_receipt(self):
        command = self.command()
        self.assertTrue(self.apply()["ok"])
        self.device.writes.clear()
        for clear_memory in (False, True):
            if clear_memory:
                self.app.target_commands.seen.clear()
            atomic_json(self.data / "control-targets.json", command)
            self.app.target_commands.signature = None
            result = self.apply()
            self.assertFalse(result["ok"])
            self.assertIn("replay", result["message"])
            self.assertEqual(self.device.writes, [])
        receipt = json.loads((self.data / "control_commands" / "receipts" / f"{command['command_id']}.json").read_text())
        self.assertEqual(receipt["status"], "applied")
        self.assertEqual(self.app.run["target_revision"], 1)
        fixed_ack = json.loads((self.data / "control-targets-result.json").read_text())
        self.assertEqual(fixed_ack["status"], "rejected")
        acknowledged = cli.receipt_for(self.data, command["command_id"])
        self.assertEqual(acknowledged["status"], "applied")
        self.assertEqual(acknowledged["target_revision"], 1)
        self.assertEqual(self.device.writes, [])

    def test_startup_artifact_and_prior_instance_timestamp_never_apply(self):
        old = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
        command = self.command(created_at=old)
        inbox = TargetCommandInbox(self.data)
        self.assertIsNone(inbox.poll(self.app))
        command["command_id"] = "rewrite-old-instance"
        atomic_json(self.data / "control-targets.json", command)
        result = inbox.poll(self.app)
        self.assertFalse(result["ok"])
        self.assertIn("predates", result["message"])
        self.assertEqual(self.device.writes, [])

    def test_receipt_failure_and_invalid_target_preserve_old_run(self):
        self.command()
        original = self.app.target_commands.write_json
        def broken_receipt(path, value):
            if value.get("status") == "received":
                raise OSError("receipt storage unavailable")
            return original(path, value)
        with patch.object(self.app.target_commands, "write_json", side_effect=broken_receipt):
            self.assertFalse(self.apply()["ok"])
        self.assertEqual(self.device.writes, [])
        self.assertTrue(self.app.recording)
        self.command({"humidity": 101.})
        self.assertFalse(self.apply()["ok"])
        self.assertEqual(self.device.writes, [])
        self.assertEqual(self.app.run["target_revision"], 0)
        self.assertFalse(self.app.emergency.is_set())

    def test_failed_fixed_ack_is_discoverable_in_per_command_receipt(self):
        command = self.command()
        original = self.app.target_commands.write_json
        def held_ack(path, value):
            if Path(path).name == "control-targets-result.json":
                raise PermissionError("held by another application")
            return original(path, value)
        with patch.object(self.app.target_commands, "write_json", side_effect=held_ack):
            self.assertTrue(self.apply()["ok"])
        result = cli.receipt_for(self.data, command["command_id"])
        self.assertEqual(result["status"], "applied")
        self.assertEqual(result["target_revision"], 1)

    def test_cli_status_is_read_only_and_old_recording_archives_are_ignored(self):
        before = sorted(str(path) for path in self.data.rglob("*"))
        with contextlib.redirect_stdout(io.StringIO()) as captured:
            self.assertEqual(cli.main(["--data-dir", str(self.data), "--status"]), 0)
        self.assertEqual(before, sorted(str(path) for path in self.data.rglob("*")))
        self.assertTrue(json.loads(captured.getvalue())["interface_available"])
        archive = self.data / "20200101-000000-aaaaaa"
        archive.mkdir()
        dump_json(archive / "run.json", dict(self.app.run, id=archive.name))
        (archive / "samples.csv").write_text("timestamp,elapsed_s\n2020-01-01T00:00:00+00:00,1\n")
        (self.data / "control-targets-status.json").unlink()
        status = cli.read_status(self.data)
        self.assertFalse(status["interface_available"])
        self.assertEqual(status["run_id"], self.app.run["id"])
        self.assertFalse((self.data / "control-targets.json").exists())

    def test_cli_rejects_ambiguous_fresh_archives(self):
        (self.data / "control-targets-status.json").unlink()
        other = self.data / "20260101-000000-bbbbbb"
        other.mkdir()
        dump_json(other / "run.json", dict(self.app.run, id=other.name))
        (other / "samples.csv").write_text("timestamp,elapsed_s\n" + utc_now() + ",1\n")
        with self.assertRaisesRegex(TargetCommandError, "ambiguous"):
            cli.read_status(self.data)

    def test_cli_atomic_submission_waits_for_fake_app_ack(self):
        finished = threading.Event()
        def worker():
            while not finished.wait(.01):
                with self.app.operations:
                    self.app.target_commands.poll(self.app)
        thread = threading.Thread(target=worker)
        thread.start()
        try:
            result = cli.submit(self.data, {"humidity": 64.}, wait_s=3.)
        finally:
            finished.set()
            thread.join(3)
        self.assertTrue(result["ok"])
        self.assertEqual(result["targets"], dict(temperature=40., humidity=64.))
        self.assertTrue(all(channel in (3, 4) for _, channel, _ in self.device.writes))


if __name__ == "__main__":
    unittest.main()
