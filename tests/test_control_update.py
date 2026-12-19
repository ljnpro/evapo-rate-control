"""Online feedback updates are exercised only with offline fake controllers."""
import copy
import csv
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
import interlock
from server import Dashboard, dump_json
from test_dashboard import SpyController


class ControlUpdateTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.data = Path(self.directory.name) / "data" / "runs"
        self.original_class = interlock.SoftwarePairController
        self.app = Dashboard(self.data)
        self.device = SpyController()
        self.device.fixed_readings = [30., 30., 50., 50.]
        self.app.controller = self.device
        self.app._accept(self.device.read_snapshot())
        self.counter = 0

    def tearDown(self):
        self.app.close()
        interlock.SoftwarePairController = self.original_class
        self.directory.cleanup()

    def start(self):
        self.app.start(dict(setpoints=[40., 40., 70., 70.], control_engine="software", control_mode="hold"))
        self.app.poll_once()
        self.device.writes.clear()

    def request(self, *, mutate_source=None, change=None, outside=False):
        self.counter += 1
        version = f"offline-hot-test-{self.counter}"
        source = (ROOT / "app" / "control.py").read_text(encoding="utf-8")
        import re
        source = re.sub(r'^ALGORITHM_VERSION = .+$', f'ALGORITHM_VERSION = "{version}"', source, flags=re.MULTILINE)
        if "CONTROL_STATE_SCHEMA =" not in source:
            source += "\nCONTROL_STATE_SCHEMA = 1\n"
        source = source.replace("ControlTuning(.55,", "ControlTuning(.57,")
        source = source.replace("self.latest_pv = None", "self.latest_pv = None\n        self.hot_default_field = 123")
        if mutate_source:
            source = mutate_source(source)
        directory = Path(self.directory.name) / "outside" if outside else self.data / "control_updates"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"candidate-{self.counter}.py"
        path.write_text(source, encoding="utf-8")
        request = dict(schema=1, request_id=f"offline-{self.counter}", module_path=str(path.resolve()),
                       sha256=hashlib.sha256(path.read_bytes()).hexdigest(), algorithm_version=version, state_schema=1)
        if change:
            request.update(change)
        dump_json(self.data / "control-update.json", request)
        return request

    def apply(self):
        with self.app.operations:
            self.app._check_control_update()
        return json.loads((self.data / "control-update-result.json").read_text(encoding="utf-8"))

    def test_active_migration_retains_targets_outputs_dwell_and_inflight_state(self):
        self.start()
        old = [pair.control for pair in self.app.supervisor.pairs]
        old[0].integral = .31
        old[0].response_model.history = [(1., 2., 1, .5, 0)]
        old[0].response_model.fits = {1: dict(gain=.1, delay_s=6., tau_s=8., drift_per_s=0.)}
        original = [copy.deepcopy(vars(control)) for control in old]
        guards = [(p.active_channel, p.blocked_until, p.target, p.single_direction) for p in self.app.supervisor.pairs]
        compressor = self.app.supervisor.compressor_blocked_until
        request = self.request()
        result = self.apply()
        self.assertEqual(result["status"], "applied")
        self.assertTrue(self.app.recording)
        self.assertEqual(self.device.writes, [])
        self.assertFalse(self.app.emergency.is_set())
        self.assertEqual(compressor, self.app.supervisor.compressor_blocked_until)
        self.assertEqual(guards, [(p.active_channel, p.blocked_until, p.target, p.single_direction) for p in self.app.supervisor.pairs])
        for index, pair in enumerate(self.app.supervisor.pairs):
            self.assertIsNot(pair.control, old[index])
            self.assertIsNot(pair.control.response_model, old[index].response_model)
            self.assertEqual(pair.control.last_transition, original[index]["last_transition"])
            self.assertEqual(pair.control.response_model.history, original[index]["response_model"].history)
            self.assertEqual(pair.control.response_model.hot_default_field, 123)
        self.assertEqual(self.app.supervisor.pairs[0].control.integral, .31)
        self.assertEqual(self.app.supervisor.pairs[0].control.tuning.proportional, .57)
        self.assertEqual(self.app.active_control_algorithm, request["algorithm_version"])
        self.assertEqual(self.app.run["control_algorithm"], request["algorithm_version"])

    def test_csv_version_and_durable_history_then_new_start_use_active_module(self):
        self.start()
        run_id = self.app.run["id"]
        original_version = self.app.run["control_algorithm"]
        request = self.request()
        self.assertTrue(self.apply()["ok"])
        self.app._sample()
        metadata = json.loads((self.data / run_id / "run.json").read_text())
        self.assertEqual(metadata["algorithm_history"][-1]["status"], "applied")
        self.assertEqual(metadata["algorithm_history"][-1]["sha256"], request["sha256"])
        self.assertIn("timestamp_eastern", metadata["algorithm_history"][-1])
        with (self.data / run_id / "samples.csv").open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(rows[0]["control_algorithm"], original_version)
        self.assertEqual(rows[-1]["control_algorithm"], request["algorithm_version"])
        self.app.stop(False)
        self.app.override_stop_lock()
        self.start()
        self.assertEqual(self.app.run["control_algorithm"], request["algorithm_version"])
        self.assertIs(type(self.app.supervisor.pairs[0].control), interlock.SoftwarePairController)

    def test_bad_hash_schema_import_path_and_constructor_preserve_running_control(self):
        self.start()
        cases = [dict(change={"sha256": "0" * 64}), dict(change={"state_schema": 2}),
                 dict(mutate_source=lambda s: s + "\nimport os\n"), dict(outside=True),
                 dict(mutate_source=lambda s: s.replace("self.kind = kind", "raise RuntimeError('bad constructor')\n        self.kind = kind")),
                 dict(mutate_source=lambda s: s + "\nCONTROL_STATE_SCHEMA = True\n")]
        for case in cases:
            with self.subTest(case=case):
                old = [pair.control for pair in self.app.supervisor.pairs]
                version = self.app.active_control_algorithm
                self.request(**case)
                result = self.apply()
                self.assertEqual(result["status"], "rejected")
                self.assertEqual([pair.control for pair in self.app.supervisor.pairs], old)
                self.assertEqual(self.app.active_control_algorithm, version)
                self.assertTrue(self.app.recording)
                self.assertFalse(self.app.emergency.is_set())
                self.assertEqual(self.device.writes, [])

    def test_migration_failure_does_not_commit_first_pair(self):
        class CannotCopy:
            def __deepcopy__(self, memo):
                raise ValueError("incompatible state")
        self.start()
        old = [p.control for p in self.app.supervisor.pairs]
        old[1].migration_test = CannotCopy()
        self.request()
        self.assertFalse(self.apply()["ok"])
        self.assertEqual([p.control for p in self.app.supervisor.pairs], old)
        self.assertEqual(self.device.writes, [])
        del old[1].migration_test

    def test_active_step_exception_and_invalid_decisions_reject_without_commit(self):
        self.start()
        wrappers = [
            "raise RuntimeError('step failure')",
            "if kwargs.get('active_direction'):\n        raise RuntimeError('active feedback failure')\n    return _original_step(self, **kwargs)",
            "decision = _original_step(self, **kwargs)\n    decision['requested_direction'] = True\n    return decision",
            "decision = _original_step(self, **kwargs)\n    decision['duty'] = float('nan')\n    return decision",
            "decision = _original_step(self, **kwargs)\n    decision['demand'] = 2.\n    return decision",
        ]
        for body in wrappers:
            with self.subTest(body=body):
                old = [p.control for p in self.app.supervisor.pairs]
                states = [copy.deepcopy(vars(p.control)) for p in self.app.supervisor.pairs]
                self.request(mutate_source=lambda source: source +
                    "\n_original_step = SoftwarePairController.step\ndef _test_step(self, **kwargs):\n    " + body +
                    "\nSoftwarePairController.step = _test_step\n")
                result = self.apply()
                self.assertFalse(result["ok"])
                self.assertEqual([p.control for p in self.app.supervisor.pairs], old)
                for old_control, state in zip(old, states):
                    self.assertEqual(old_control.last_transition, state["last_transition"])
                    self.assertEqual(old_control.response_model.history, state["response_model"].history)
                self.assertTrue(self.app.recording)
                self.assertFalse(self.app.emergency.is_set())
                self.assertEqual(self.device.writes, [])

    def test_migrated_history_exception_is_detected_on_detached_probe(self):
        self.start()
        old = [p.control for p in self.app.supervisor.pairs]
        old[1].response_model.history = [(1., 2., 1, .5, 0)]
        old[1].response_model.hot_probe_marker = True
        before = copy.deepcopy(old[1].response_model.history)
        self.request(mutate_source=lambda source: source + """
_original_step = SoftwarePairController.step
def _test_step(self, **kwargs):
    if getattr(self.response_model, 'hot_probe_marker', False):
        self.response_model.history.clear()
        raise RuntimeError('migrated response incompatible')
    return _original_step(self, **kwargs)
SoftwarePairController.step = _test_step
""")
        result = self.apply()
        self.assertFalse(result["ok"])
        self.assertIn("migrated response incompatible", result["error"])
        self.assertEqual([p.control for p in self.app.supervisor.pairs], old)
        self.assertEqual(old[1].response_model.history, before)
        self.assertEqual(self.device.writes, [])
        self.assertTrue(self.app.recording)

    def test_metadata_failure_rejects_before_commit_but_keeps_experiment_running(self):
        self.start()
        old = [p.control for p in self.app.supervisor.pairs]
        self.request()
        with patch.object(self.app, "_write_run_json", side_effect=OSError("all metadata stores unavailable")):
            self.assertFalse(self.apply()["ok"])
        self.assertEqual([p.control for p in self.app.supervisor.pairs], old)
        self.assertTrue(self.app.recording)
        self.assertEqual(self.device.writes, [])
        self.assertNotIn("algorithm_update_pending", self.app.run)

    def test_stop_lock_and_compressor_timer_are_never_cleared(self):
        self.start()
        self.app.stop(False)
        self.device.writes.clear()
        deadline = self.app.supervisor.compressor_blocked_until
        self.request()
        self.assertTrue(self.apply()["ok"])
        self.assertTrue(self.app.emergency.is_set())
        self.assertEqual(deadline, self.app.supervisor.compressor_blocked_until)
        self.assertEqual(self.device.writes, [])

    def test_busy_poll_queues_request_and_processes_once_when_free(self):
        self.start()
        request = self.request()
        held, release = threading.Event(), threading.Event()
        def hold():
            with self.app.operations:
                held.set()
                release.wait(3)
        thread = threading.Thread(target=hold)
        thread.start()
        self.assertTrue(held.wait(2))
        self.app.poll_once()
        self.assertNotIn(request["request_id"], self.app._control_update_seen)
        release.set()
        thread.join(3)
        with patch.object(self.app.supervisor, "tick", side_effect=lambda *_: self.device.read_snapshot()):
            self.app.poll_once()
            self.app.poll_once()
        history = self.app.run["algorithm_history"]
        self.assertEqual(sum(row.get("request_id") == request["request_id"] for row in history), 1)
        self.assertEqual(self.device.writes, [])

    def test_stop_intent_during_metadata_save_supersedes_update(self):
        self.start()
        old = [p.control for p in self.app.supervisor.pairs]
        self.request()
        original = self.app._write_run_json
        def save_then_stop(*args):
            result = original(*args)
            self.app.latch_stop(False)
            return result
        with patch.object(self.app, "_write_run_json", side_effect=save_then_stop):
            self.assertFalse(self.apply()["ok"])
        self.assertEqual([p.control for p in self.app.supervisor.pairs], old)
        self.assertTrue(self.app.emergency.is_set())
        self.assertEqual(self.device.writes, [])

    def test_profile_history_orders_actual_instants_across_offsets(self):
        self.start()
        profile = copy.deepcopy(self.app.run["hardware_profile"])
        first = self.data / "20261031-000001-aaaaaa" / "run.json"
        second = self.data / "20261031-000002-bbbbbb" / "run.json"
        first.parent.mkdir()
        second.parent.mkdir()
        dump_json(first, dict(id=first.parent.name, started_at="2026-10-31T10:00:00+08:00", hardware_profile=profile))
        dump_json(second, dict(id=second.parent.name, started_at="2026-10-31T03:00:00+00:00", hardware_profile=profile))
        # The profile itself carries the fixture's original run_id; selection
        # is proven by a unique profile marker as well as actual instant order.
        second_record = json.loads(second.read_text())
        second_record["hardware_profile"]["test_latest"] = True
        dump_json(second, second_record)
        with patch.object(self.app, "_metadata_paths", return_value=[first, second]):
            self.assertTrue(self.app._profile_history().get("test_latest"))


if __name__ == "__main__":
    unittest.main()
