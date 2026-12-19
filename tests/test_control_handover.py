"""Explicit restart observations use temporary CSVs and in-memory controllers."""
import copy
import csv
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
from control_handover import HandoverError, load_observations
from server import Dashboard, dump_json
from test_control_profile import ProfileDevice


def iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="milliseconds")


class ObservationHandoverTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data = Path(self.temp.name) / "runs"
        self.device = ProfileDevice()
        self.device.readings = [40., 40.2, 26., 26.2]
        self.original = Dashboard(self.data)
        self.original.mode = "serial"  # ProfileDevice never opens a serial port.
        self.original.controller = self.device
        self.original._accept(self.device.read_snapshot())
        self.targets = dict(setpoints=[40., 40., 25., 25.], control_engine="software", control_mode="hold")
        self.original.start(self.targets)
        self.original.stop(False)
        self.run_id = self.original.run["id"]
        self.directory = self.data / self.run_id
        self.metadata = json.loads((self.directory / "run.json").read_text())
        self.utc = time.time()
        self.ended = self.utc - 10.
        self.metadata.update(started_at=iso(self.ended - 200), ended_at=iso(self.ended),
                             last_sample_at=iso(self.ended), samples=201)
        for restoration in (self.metadata["profile_restoration"], self.metadata["hardware_profile"]["restoration"]):
            restoration.update(requested_at=iso(self.ended - .2), completed_at=iso(self.ended - .1))
        self.write_metadata()
        fields = ["timestamp", "valid", "control_engine", "temperature_target", "humidity_target"]
        fields += [f"{key}{i}" for key in ("pv", "output", "disabled") for i in range(1, 5)]
        self.rows = []
        for index in range(201):
            values = [40., 40.2, 26. + (200 - index) * .008, 26.2 + (200 - index) * .008]
            row = dict(timestamp=iso(self.ended - 200 + index), valid=True,
                       control_engine="software", temperature_target=40., humidity_target=25.)
            for channel in range(1, 5):
                row[f"pv{channel}"] = values[channel - 1]
                row[f"disabled{channel}"] = index == 200 or channel != 3
                row[f"output{channel}"] = 100 if channel == 3 and index < 200 else 0
            self.rows.append(row)
        self.fields = fields
        self.write_rows()
        self.device.writes.clear()
        self.reopened = None

    def tearDown(self):
        if self.reopened:
            self.reopened.close()
        self.original.close()
        self.temp.cleanup()

    def write_metadata(self):
        dump_json(self.directory / "run.json", self.metadata)

    def write_rows(self):
        with (self.directory / "samples.csv").open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=self.fields)
            writer.writeheader()
            writer.writerows(self.rows)

    def load(self, **changes):
        args = dict(channels=self.device.read_snapshot(), mode="serial", port="COM3", address=1,
                    engine="software", targets=self.targets["setpoints"], control_mode="hold",
                    now_utc=self.utc, now_mono=1000.)
        args.update(changes)
        return load_observations(self.directory, self.run_id, **args)

    def reopen(self, handover=True):
        self.reopened = Dashboard(self.data, handover_run=self.run_id if handover else None)
        self.reopened.mode = "serial"
        self.reopened.controller = self.device
        self.reopened._accept(self.device.read_snapshot())
        return self.reopened

    def test_raw_handover_preserves_ages_and_output_without_claimed_state(self):
        staged = self.load()
        self.assertEqual(len(staged["observations"]), 201)
        self.assertAlmostEqual(staged["observations"][-1]["now"], 990., delta=.002)
        self.assertAlmostEqual(staged["observations"][0]["now"], 790., delta=.002)
        self.assertEqual(staged["observations"][0]["direction"], -1)
        self.assertEqual(staged["observations"][0]["output"], 100.)
        self.assertEqual(staged["observations"][-1]["direction"], 0)
        self.assertAlmostEqual(staged["observations"][-1]["pv"], 26.1)
        self.assertEqual(self.device.writes, [])

    def test_opt_in_does_not_start_and_next_explicit_start_seeds_once(self):
        app = self.reopen()
        self.assertFalse(app.recording)
        self.assertEqual(self.device.writes, [])
        app.start(self.targets)
        handover = app.run["control_handover"]
        self.assertEqual(handover["status"], "seeded")
        self.assertTrue(handover["result"]["accepted"])
        self.assertTrue(handover["result"]["drying_response_observed"])
        control = app.supervisor.pairs[1].control
        self.assertEqual(control.credit, 0.)
        self.assertEqual(control.integral, 0.)
        self.assertEqual(control.direction, 0)
        self.assertEqual(control.response_model.fits, {})
        self.assertTrue(control.response_model.history)
        self.assertTrue(all(self.device.disabled))
        app.stop(False)
        app.override_stop_lock()
        app.start(self.targets)
        self.assertNotIn("control_handover", app.run)

    def test_default_new_start_never_imports_prior_observations(self):
        app = self.reopen(handover=False)
        app.start(self.targets)
        self.assertNotIn("control_handover", app.run)
        self.assertEqual(app.supervisor.pairs[1].control.response_model.history, [])

    def test_stale_different_targets_port_engine_and_current_context_reject(self):
        altered = self.device.read_snapshot()
        altered[2]["pv"] += 4.
        for changes in (dict(now_utc=self.utc + 121), dict(port="COM4"), dict(engine="classic"),
                        dict(targets=[40., 40., 26., 26.]), dict(channels=altered), dict(mode="simulation")):
            with self.subTest(changes=changes), self.assertRaises(HandoverError):
                self.load(**changes)
        self.assertEqual(self.device.writes, [])

    def test_unverified_stop_restore_and_final_raw_flags_reject(self):
        original = copy.deepcopy(self.metadata)
        for status in ("recording", "fault_stopped", "stopped_unconfirmed"):
            self.metadata = dict(original, status=status)
            self.write_metadata()
            with self.assertRaises(HandoverError):
                self.load()
        self.metadata = copy.deepcopy(original)
        self.metadata["profile_restoration"]["output_disable_confirmed"] = False
        self.write_metadata()
        with self.assertRaisesRegex(HandoverError, "unconfirmed"):
            self.load()
        self.metadata = original
        self.write_metadata()
        self.rows[-1]["disabled3"] = False
        self.write_rows()
        with self.assertRaisesRegex(HandoverError, "final raw"):
            self.load()

    def test_invalid_or_changed_context_does_not_bridge_a_false_quiet_window(self):
        self.rows[-30]["valid"] = False
        self.write_rows()
        with self.assertRaisesRegex(HandoverError, "one minute"):
            self.load()

    def test_rejected_handover_is_advisory_and_normal_start_still_works(self):
        app = self.reopen()
        app.port = "COM4"
        app.start(self.targets)
        self.assertTrue(app.recording)
        self.assertEqual(app.run["control_handover"]["status"], "skipped")
        self.assertEqual(app.supervisor.pairs[1].control.response_model.history, [])
        self.assertFalse(app.emergency.is_set())

    def test_bad_seed_cannot_restore_arbitrary_effort_or_change_timing(self):
        app = self.reopen()
        from control import SoftwarePairController
        def bad_seed(control, observations):
            control.integral = .9
            control.credit = 50.
            return dict(accepted=True)
        with patch.object(SoftwarePairController, "seed_drying_observations", bad_seed):
            app.start(self.targets)
        self.assertEqual(app.run["control_handover"]["status"], "skipped")
        control = app.supervisor.pairs[1].control
        self.assertEqual(control.integral, 0.)
        self.assertEqual(control.credit, 0.)
        self.assertTrue(app.recording)
        self.assertTrue(all(self.device.disabled))


if __name__ == "__main__":
    unittest.main()
