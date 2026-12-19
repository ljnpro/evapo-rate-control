"""Selected sensor health and immutable UI snapshots; fake controller only."""
import copy
import json
import threading
import unittest

import test_control_profile as fixtures


class SensorScopeTests(unittest.TestCase):
    setUp = fixtures.ProfileSessionTests.setUp
    tearDown = fixtures.ProfileSessionTests.tearDown
    start = fixtures.ProfileSessionTests.start

    def _temperature_only(self, engine="software"):
        self.start(setpoints=[70., 70., None, None], control_engine=engine)

    def _poll(self):
        self.clock += 1.
        self.app.poll_once()

    def _restart_ready(self):
        self.app.stop(False)
        self.app.override_stop_lock()

    def test_unused_bad_humidity_warns_but_preserves_temperature_control_and_raw_csv(self):
        self.device.readings[2:] = [None, float("nan")]
        for engine in ("classic", "software"):
            with self.subTest(engine=engine):
                self._temperature_only(engine)
                self._poll()
                state = self.app.state()
                self.assertTrue(state["recording"])
                self.assertFalse(state["safety"]["emergency_latched"])
                self.assertIn("Humidity sensor unavailable", state["control_warning"])
                self.assertAlmostEqual(state["interlock"]["temperature"]["mean_pv"], 60.1)
                self.assertIsNone(state["interlock"]["humidity"]["mean_pv"])
                self.assertIsNone(state["channels"][2]["pv"])
                self.assertIsNone(state["channels"][3]["pv"])
                json.dumps(state, allow_nan=False)
                self.app.stop(False)
                rows = self.app.export_json(self.app.run["id"])["samples"]
                self.assertGreaterEqual(len(rows), 2)
                for row in rows:
                    self.assertTrue(row["valid"])
                    self.assertTrue(row["temperature_valid"])
                    self.assertFalse(row["humidity_valid"])
                    self.assertTrue(row["sensor_valid1"])
                    self.assertFalse(row["sensor_valid3"])
                    self.assertEqual(row["pv1"], 60.)
                    self.assertAlmostEqual(row["temperature_mean"], 60.1)
                    self.assertIsNone(row["pv3"])
                    self.assertIsNone(row["pv4"])
                    self.assertIsNone(row["humidity_mean"])
                self.app.override_stop_lock()

    def test_selected_bad_temperature_remains_hard_fault_in_both_engines(self):
        for engine in ("classic", "software"):
            with self.subTest(engine=engine):
                self.device.readings[0] = 60.
                self._temperature_only(engine)
                self.device.readings[0] = None
                self._poll()
                self.assertFalse(self.app.recording)
                self.assertTrue(self.app.emergency.is_set())
                self.assertTrue(all(self.device.disabled))
                self.assertTrue(self.app.stop_confirmed)
                self.assertEqual(self.app.run["status"], "fault_stopped")
                self.app.override_stop_lock()

    def test_unselected_output_enabled_is_hard_fault_even_with_bad_unused_pv(self):
        for engine in ("classic", "software"):
            with self.subTest(engine=engine):
                self.device.readings[2:] = [None, None]
                self._temperature_only(engine)
                self.device.disabled[2] = False
                self._poll()
                self.assertFalse(self.app.recording)
                self.assertTrue(self.app.emergency.is_set())
                self.assertTrue(all(self.device.disabled))
                self.app.override_stop_lock()

    def test_adding_bad_pair_rejects_only_edit_and_preserves_healthy_run(self):
        for engine in ("classic", "software"):
            with self.subTest(engine=engine):
                self.device.readings[2:] = [None, None]
                self._temperature_only(engine)
                self._poll()
                writes, disabled = list(self.device.writes), list(self.device.disabled)
                result = self.app.update_targets(dict(fixtures.TARGETS, control_engine=engine))
                self.assertIn("target_update_rejected", result)
                self.assertTrue(self.app.recording)
                self.assertFalse(self.app.emergency.is_set())
                self.assertEqual(self.device.writes, writes)
                self.assertEqual(self.device.disabled, disabled)
                self.assertEqual(self.app.run["setpoints"], [70., 70., None, None])
                self.assertEqual(self.app.run["target_revision"], 0)
                self._restart_ready()

    def test_monitor_only_run_allows_all_pvs_unavailable_and_keeps_all_outputs_off(self):
        self._temperature_only()
        self.app.update_targets(dict(fixtures.TARGETS, setpoints=[None] * 4))
        self.device.readings = [None] * 4
        self._poll()
        self.assertTrue(self.app.recording)
        self.assertFalse(self.app.emergency.is_set())
        self.assertTrue(all(self.device.disabled))
        self.assertTrue(self.app.samples[-1]["valid"])
        self.assertFalse(self.app.samples[-1]["temperature_valid"])
        self.assertFalse(self.app.samples[-1]["humidity_valid"])

    def test_first_idle_poll_with_missing_rh_is_warning_and_temp_start_succeeds(self):
        self.device.readings[2:] = [None, None]
        self.app.idle_safe_monitor = True
        self._poll()
        self.assertFalse(self.app.emergency.is_set())
        self.assertIsNone(self.app.error)
        self.assertIn("Humidity sensor unavailable", self.app.state()["control_warning"])
        self.assertEqual(self.device.writes, [])
        self._temperature_only()
        self.assertTrue(self.app.recording)

    def test_override_all_bad_pvs_never_enables_then_selected_start_rejects(self):
        self.device.readings = [None] * 4
        self.app.emergency.set()
        writes = list(self.device.writes)
        state = self.app.override_stop_lock()
        self.assertFalse(state["safety"]["emergency_latched"])
        self.assertTrue(state["safety"]["stop_confirmed"])
        self.assertEqual(self.device.writes, writes)
        for engine in ("legacy", "classic", "software"):
            with self.subTest(engine=engine):
                with self.assertRaisesRegex(RuntimeError, "Sensor fault"):
                    self._temperature_only(engine)
                self.assertEqual(self.device.writes, writes)
                self.assertFalse(self.app.recording)
                self.assertTrue(all(self.device.disabled))
        self.device.readings[:2] = [60., 60.2]
        self._temperature_only()
        self.assertTrue(self.app.recording)

    def test_idle_unexpected_output_is_still_hard_with_all_bad_pvs(self):
        self.app.idle_safe_monitor = True
        self.device.readings = [None] * 4
        self.device.disabled[0] = False
        self._poll()
        self.assertTrue(self.app.emergency.is_set())
        self.assertTrue(self.app.stop_confirmed)
        self.assertTrue(all(self.device.disabled))

    def test_legacy_active_control_keeps_all_sensor_health_contract(self):
        self._temperature_only("legacy")
        self.device.readings[2] = None
        self._poll()
        self.assertFalse(self.app.recording)
        self.assertTrue(self.app.emergency.is_set())
        self.assertTrue(all(self.device.disabled))

    def test_state_is_detached_during_apply_and_profile_restoration(self):
        self._temperature_only()
        snapshot = self.app.state()
        frozen = copy.deepcopy(snapshot)
        done, entered = threading.Event(), threading.Event()
        errors, counts = [], []

        def read_ui():
            try:
                entered.set()
                count = 0
                while not done.is_set():
                    value = self.app.state()
                    json.dumps(value, allow_nan=False)
                    count += 1
                counts.append(count)
            except BaseException as exc:
                errors.append(exc)

        reader = threading.Thread(target=read_ui)
        reader.start()
        self.assertTrue(entered.wait(1))
        try:
            for index in range(16):
                value = 70. + (index + 1) % 2
                self.app.update_targets(dict(fixtures.TARGETS, setpoints=[value, value, None, None]))
                self._poll()
            self.app.stop(False)
        finally:
            done.set()
            reader.join(5)
        self.assertFalse(reader.is_alive())
        self.assertEqual(errors, [])
        self.assertGreater(counts[0], 1)
        self.assertEqual(snapshot, frozen)
        self.assertNotIn("profile_restoration", snapshot["run"])
        detached = self.app.state()
        detached["run"]["hardware_profile"]["original_hysteresis"][0] = 999.
        detached["run"]["target_history"].clear()
        detached["channels"][0]["parameters"]["hy"] = 999.
        self.assertEqual(self.app.run["hardware_profile"]["original_hysteresis"][0], 3.)
        self.assertEqual(len(self.app.run["target_history"]), 17)
        self.assertEqual(self.app.channels[0]["parameters"]["hy"], 3.)


if __name__ == "__main__":
    unittest.main()
