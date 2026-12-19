import csv
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from server import Dashboard, SimulationController
from interlock import InterlockSupervisor


TARGETS = dict(setpoints=[25., 25., 50., 50.], bindings=dict(temperature=True, humidity=True))


class SpyController(SimulationController):
    def __init__(self):
        super().__init__()
        self.writes = []
        self.fail_stop = set()
        self.fail_sp = None
        self.bad_sensor = False
        self.fixed_readings = None

    def set_setpoint(self, channel, value):
        offset = 0 if channel <= 2 else 2
        assert all(self.disabled[offset:offset+2]), "SP changed before its pair was disabled"
        self.writes.append(("sp", channel, value))
        if channel == self.fail_sp:
            raise RuntimeError("injected write failure")
        super().set_setpoint(channel, value)

    def set_output_disabled(self, channel, disabled):
        if not disabled:
            opposite = channel + 1 if channel % 2 else channel - 1
            assert self.disabled[opposite-1], "opposite outputs enabled together"
        self.writes.append(("out", channel, disabled))
        if disabled and channel in self.fail_stop:
            raise RuntimeError("injected stop failure")
        super().set_output_disabled(channel, disabled)

    def read_snapshot(self):
        result = super().read_snapshot()
        if self.fixed_readings is not None:
            for channel, value in zip(result, self.fixed_readings):
                channel["pv"] = value
        if self.bad_sensor:
            result[0].update(pv=None, sensor_error="HH")
        return result


class FakeSerialController(SpyController):
    """A serial-shaped test double; never imports pyserial or opens a port."""
    def __init__(self):
        super().__init__()
        self.disabled = [False] * 4
        self.connect_calls = 0
        self.close_calls = 0
        self.read_calls = 0
        self.fail_connect = False
        self.fail_read_at = None

    def connect(self):
        self.connect_calls += 1
        if self.fail_connect:
            raise OSError("injected serial open failure")
        return self.read_snapshot()

    def read_snapshot(self):
        self.read_calls += 1
        if self.read_calls == self.fail_read_at:
            raise OSError("injected serial read failure")
        return super().read_snapshot()

    def close(self):
        self.close_calls += 1


class FakeSerialFactory:
    def __init__(self, *devices):
        self.devices = list(devices)
        self.calls = []

    def __call__(self, port, baudrate=9600, address=1):
        self.calls.append(dict(port=port, baudrate=baudrate, address=address))
        if not self.devices:
            raise AssertionError("Unexpected fake serial connection")
        return self.devices.pop(0)


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.clock_now = 1000.
        self.clock = lambda: self.clock_now
        self.clock_patch = patch("server.time.monotonic", side_effect=self.clock)
        self.clock_patch.start()
        def known_off_supervisor(**kwargs):
            guard = InterlockSupervisor(clock=self.clock, **kwargs)
            guard.bind_device(("simulation", "COM3", 1))
            guard.restore_output_off_ages(dict.fromkeys(range(1, 5), 3600.))
            return guard
        self.supervisor_patch = patch("server.InterlockSupervisor", side_effect=known_off_supervisor)
        self.supervisor_patch.start()
        self.app = Dashboard(self.temp.name)
        self.app.supervisor.clock = self.clock
        self.device = SpyController()
        self.app.controller = self.device

    def tearDown(self):
        self.app.close()
        self.supervisor_patch.stop()
        self.clock_patch.stop()
        self.temp.cleanup()

    def advance(self, seconds):
        self.clock_now += seconds
        self.app.poll_once()

    def test_start_disables_before_sp_and_records_without_initial_buffer(self):
        parameters_before = self.device.read_parameters()
        self.app.start(TARGETS)
        expected = [("out", i, True) for i in range(1, 5)] + [("sp", i, v) for i, v in enumerate(TARGETS["setpoints"], 1)]
        self.assertEqual(self.device.writes, expected)
        self.assertTrue(self.app.recording)
        self.assertTrue(self.app.control_owned)
        self.assertTrue(all(self.device.disabled))
        self.assertEqual(self.app.state()["interlock"]["temperature"]["phase"], "idle")
        self.assertEqual(self.app.state()["interlock"]["temperature"]["remaining_s"], 0)
        for before, after in zip(parameters_before, self.device.read_parameters()):
            self.assertEqual({k: v for k, v in before.items() if k != "sp"}, {k: v for k, v in after.items() if k != "sp"})
        self.app.poll_once()
        self.assertEqual(self.device.disabled, [True, False, True, False])
        run_id = self.app.run["id"]
        self.app.stop(False)
        self.assertFalse(self.app.recording)
        self.assertTrue(all(self.device.disabled))
        self.assertTrue(self.app.stop_confirmed)
        export = self.app.export_json(run_id)
        self.assertGreaterEqual(len(export["samples"]), 3)
        self.assertEqual(export["metadata"]["status"], "stopped")
        self.assertEqual(export["samples"][0]["temperature_phase"], "idle")
        self.assertEqual(export["samples"][0]["humidity_phase"], "idle")
        self.assertEqual(export["samples"][0]["temperature_buffer_s"], 0.)
        self.assertTrue((Path(self.temp.name) / run_id / "export.json").exists())
        with (Path(self.temp.name) / run_id / "samples.csv").open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(float(rows[0]["sp4"]), 50)
        self.assertEqual(rows[-1]["disabled1"], "True")

    def test_invalid_binding_or_range_does_not_write(self):
        for points in ([25, 26, 50, 50], [25, 25, 101, 101], [float("nan"), 25, 50, 50], [25.01, 25.01, 50, 50]):
            with self.assertRaises(ValueError):
                self.app.start(dict(TARGETS, setpoints=points))
        self.assertEqual(self.device.writes, [])

    def test_single_reaches_once_keeps_recording_and_target_edit_rearms_only_changed_pair(self):
        self.device.fixed_readings = [20., 20., 40., 40.]
        self.app.start(TARGETS)
        self.app.poll_once()
        self.device.fixed_readings = [25., 25., 50., 50.]
        self.advance(1)
        state = self.app.state()
        self.assertTrue(state["interlock"]["completed"])
        self.assertTrue(state["recording"])
        self.assertTrue(all(self.device.disabled))
        before = list(self.device.writes)
        self.device.fixed_readings = [20., 20., 40., 40.]
        self.advance(10)
        self.assertEqual(self.device.writes, before, "Single Test must not cycle after reaching")
        self.app.update_targets(dict(TARGETS, setpoints=[26., 26., 50., 50.]))
        self.app.poll_once()
        state = self.app.state()
        self.assertEqual(self.device.disabled, [True, False, True, True])
        self.assertFalse(state["interlock"]["completed"])
        self.assertFalse(state["interlock"]["temperature"]["reached"])
        self.assertTrue(state["interlock"]["humidity"]["reached"])
        self.assertTrue(state["recording"])
        self.device.fixed_readings = [26., 26., 50., 50.]
        self.advance(1)
        self.assertTrue(self.app.state()["interlock"]["completed"])
        self.app.stop(False)
        exported = self.app.export_json(self.app.run["id"])
        rows = exported["samples"]
        self.assertTrue(any(row["temperature_reached"] and row["humidity_reached"] for row in rows))
        self.assertTrue(any(row["target_revision"] == 1 and row["humidity_reached"] for row in rows))
        self.assertIs(rows[-1]["valid"], True)
        self.assertIs(rows[-1]["temperature_reached"], True)
        self.assertIs(rows[-1]["humidity_reached"], True)
        self.assertIs(exported["metadata"]["completed_before_stop"], True)
        self.assertEqual(exported["metadata"]["reached_pairs"], dict(temperature=True, humidity=True))
        with (self.app.run_path(self.app.run["id"]) / "samples.csv").open(encoding="utf-8-sig", newline="") as stream:
            csv_rows = list(csv.DictReader(stream))
        self.assertEqual(csv_rows[-1]["temperature_reached"], "True")
        self.assertEqual(csv_rows[-1]["humidity_reached"], "True")

    def test_live_targets_add_remove_and_clear_without_disturbing_unchanged_pair(self):
        self.device.fixed_readings = [20., 20., 40., 40.]
        parameters = self.device.read_parameters()
        self.app.start(dict(TARGETS, setpoints=[25., 25., None, None], control_mode="hold"))
        self.app.poll_once()
        run_id = self.app.run["id"]
        self.assertEqual(self.device.disabled, [True, False, True, True])
        before = len(self.device.writes)
        self.app.update_targets(TARGETS)
        self.assertTrue(all(channel in (3, 4) for _, channel, _ in self.device.writes[before:]))
        self.assertEqual(self.device.disabled[:2], [True, False])
        self.app.poll_once()
        self.assertEqual(self.device.disabled, [True, False, True, False])
        before = len(self.device.writes)
        history = list(self.app.run["target_history"])
        self.app.update_targets(TARGETS)
        self.assertEqual(self.device.writes[before:], [])
        self.assertEqual(self.app.run["target_history"], history)
        # Remove temperature while humidity remains active; its SP remains 25.
        self.app.update_targets(dict(TARGETS, setpoints=[None, None, 50., 50.]))
        self.assertEqual(self.device.writes[before:], [("out", 2, True), ("out", 1, True)])
        self.assertEqual(self.device.disabled, [True, True, True, False])
        before = len(self.device.writes)
        self.app.update_targets(dict(TARGETS, setpoints=[None] * 4))
        self.assertEqual(self.device.writes[before:], [("out", 4, True), ("out", 3, True)])
        self.assertTrue(all(self.device.disabled))
        self.assertTrue(self.app.recording)
        self.assertEqual(self.app.run["id"], run_id)
        for old, current in zip(parameters, self.device.read_parameters()):
            self.assertEqual({k: v for k, v in old.items() if k != "sp"}, {k: v for k, v in current.items() if k != "sp"})
        self.app.stop(False)
        exported = self.app.export_json(run_id)
        self.assertEqual(exported["metadata"]["control_mode"], "hold")
        self.assertEqual([entry["revision"] for entry in exported["metadata"]["target_history"]], [0, 1, 2, 3])
        for entry in exported["metadata"]["target_history"]:
            self.assertTrue(entry["timestamp"])
            self.assertGreaterEqual(entry["elapsed_s"], 0)
            self.assertIn("enabled_pairs", entry)
        samples = exported["samples"]
        for revision, targets in enumerate(((25., None), (25., 50.), (None, 50.), (None, None))):
            rows = [row for row in samples if row["target_revision"] == revision]
            self.assertTrue(rows)
            for row in rows:
                self.assertEqual((row["temperature_target"], row["humidity_target"]), targets)
                self.assertIs(row["temperature_enabled"], targets[0] is not None)
                self.assertIs(row["humidity_enabled"], targets[1] is not None)
        self.assertEqual(samples[-1]["sp1"], 25.)
        self.assertEqual(samples[-1]["sp3"], 50.)

    def test_invalid_live_draft_or_mode_change_never_writes_or_revises(self):
        self.app.start(TARGETS)
        self.app.poll_once()
        before = list(self.device.writes)
        drafts = [dict(TARGETS, setpoints=values) for values in
                  ([25, None, 50, 50], [25, 25, 101, 101], [float("nan")] * 2 + [50, 50], [25.01, 25.01, 50, 50])]
        drafts += [dict(TARGETS, control_mode="hold"), dict(TARGETS, bindings=dict(temperature=False, humidity=True))]
        for data in drafts:
            with self.subTest(data=data), self.assertRaises(ValueError):
                self.app.update_targets(data)
        self.assertEqual(self.device.writes, before)
        self.assertEqual(self.app.run["target_revision"], 0)
        self.assertEqual(len(self.app.run["target_history"]), 1)
        self.assertTrue(self.app.recording)

    def test_failed_live_update_stops_all_and_preserves_failed_intent(self):
        for failure in ("sp", "readback"):
            with self.subTest(failure=failure):
                if self.app.emergency.is_set():
                    self.app.reset_emergency()
                self.device.sp = [40., 15., 40., 20.]
                self.device.fixed_readings = [20., 20., 40., 40.]
                self.app.start(dict(TARGETS, control_mode="hold"))
                self.advance(5)
                original_write = self.device.set_setpoint
                original_dump = __import__("server").dump_json
                injected = False
                def write(channel, value):
                    if failure == "sp" and channel == 2:
                        raise RuntimeError("injected target write failure")
                    if failure == "readback" and channel == 2:
                        return  # ACK without the requested SP changing.
                    return original_write(channel, value)
                def dump(path, data):
                    nonlocal injected
                    pending = data.get("target_update_pending", {})
                    match = (failure == "pending-disk" and pending.get("status") == "pending") or (failure == "applied-disk" and data.get("target_revision") == 1)
                    if match:
                        injected = True
                        raise OSError("injected target journal failure")
                    return original_dump(path, data)
                with patch.object(self.device, "set_setpoint", side_effect=write), patch("server.dump_json", side_effect=dump):
                    with self.assertRaises(RuntimeError):
                        self.app.update_targets(dict(TARGETS, setpoints=[26., 26., 50., 50.]))
                self.assertTrue(all(self.device.disabled))
                self.assertTrue(self.app.stop_confirmed)
                self.assertFalse(self.app.recording)
                self.assertTrue(self.app.emergency.is_set())
                saved = self.app.export_json(self.app.run["id"])["metadata"]
                self.assertEqual(saved["status"], "target_update_failed")
                self.assertEqual(saved["target_update_pending"]["status"], "failed")
                self.assertTrue(saved["target_update_pending"]["error"])
                if failure == "applied-disk":
                    self.assertIs(saved["target_update_pending"]["hardware_applied"], True)
                    self.assertEqual(self.device.sp[:2], [26., 26.])
                else:
                    self.assertEqual(saved["target_revision"], 0)
                    self.assertEqual(len(saved["target_history"]), 1)

    def test_emergency_interrupts_live_update_while_journal_is_blocked(self):
        self.device.fixed_readings = [20., 20., 40., 40.]
        self.app.start(dict(TARGETS, control_mode="hold"))
        self.app.poll_once()
        entered, release, stopped = threading.Event(), threading.Event(), threading.Event()
        errors = []
        original_dump = __import__("server").dump_json
        original_output = self.device.set_output_disabled
        def dump(path, data):
            if threading.current_thread().name == "target-update" and data.get("target_update_pending", {}).get("status") == "pending":
                entered.set()
                release.wait(5)
            return original_dump(path, data)
        def output(channel, disabled):
            original_output(channel, disabled)
            if channel == 4 and disabled:
                stopped.set()
        def update():
            try:
                self.app.update_targets(dict(TARGETS, setpoints=[26., 26., 50., 50.]))
            except RuntimeError as exc:
                errors.append(str(exc))
        worker = threading.Thread(target=update, name="target-update")
        stopper = threading.Thread(target=self.app.stop, name="urgent-stop")
        with patch("server.dump_json", side_effect=dump), patch.object(self.device, "set_output_disabled", side_effect=output):
            worker.start()
            try:
                self.assertTrue(entered.wait(2))
                stopper.start()
                self.assertTrue(stopped.wait(2), "urgent stop waited for target journal I/O")
                self.assertTrue(all(self.device.disabled))
            finally:
                release.set()
                worker.join(5)
                if stopper.ident is not None:
                    stopper.join(5)
        self.assertFalse(worker.is_alive() or stopper.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertEqual(self.device.sp, TARGETS["setpoints"])
        self.assertFalse(self.app.recording)
        saved = self.app.export_json(self.app.run["id"])["metadata"]
        self.assertEqual(saved["target_revision"], 0)
        self.assertEqual(saved["target_update_pending"]["status"], "interrupted")

    def test_stop_after_verified_target_write_preserves_physical_result_before_revision_commit(self):
        self.device.fixed_readings = [20., 20., 40., 40.]
        self.app.start(dict(TARGETS, control_mode="hold"))
        self.app.poll_once()
        updated = [26., 26., 50., 50.]
        original_reconfigure = self.app.supervisor.reconfigure
        def verified_then_stop(*args, **kwargs):
            result = original_reconfigure(*args, **kwargs)
            self.app.latch_stop(False)
            return result
        with patch.object(self.app.supervisor, "reconfigure", side_effect=verified_then_stop):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.app.update_targets(dict(TARGETS, setpoints=updated))
        self.assertTrue(all(self.device.disabled))
        self.assertTrue(self.app.stop_confirmed)
        self.assertFalse(self.app.recording)
        self.assertEqual(self.device.sp, updated)
        saved = self.app.export_json(self.app.run["id"])["metadata"]
        self.assertEqual(saved["status"], "stopped")
        self.assertEqual(saved["target_revision"], 0)
        self.assertEqual(len(saved["target_history"]), 1)
        pending = saved["target_update_pending"]
        self.assertEqual(pending["status"], "interrupted")
        self.assertIs(pending["hardware_applied"], True)
        self.assertEqual(pending["verified_setpoints"], updated)

    def test_stop_during_target_serial_exception_is_interrupted_not_failed(self):
        self.device.fixed_readings = [20., 20., 40., 40.]
        self.app.start(dict(TARGETS, control_mode="hold"))
        self.app.poll_once()
        def stop_then_timeout(channel, value):
            self.app.latch_stop(True)
            self.app.latch_stop(False)  # A concurrent normal stop cannot downgrade Stop All.
            raise TimeoutError("injected serial timeout during Stop All")
        with patch.object(self.device, "set_setpoint", side_effect=stop_then_timeout):
            with self.assertRaisesRegex(RuntimeError, "interrupted") as raised:
                self.app.update_targets(dict(TARGETS, setpoints=[26., 26., 50., 50.]))
        self.assertTrue(all(self.device.disabled))
        self.assertTrue(self.app.stop_confirmed)
        self.assertFalse(self.app.recording)
        self.assertIsInstance(raised.exception.__cause__.__cause__, TimeoutError)
        saved = self.app.export_json(self.app.run["id"])["metadata"]
        self.assertEqual(saved["status"], "emergency_stopped")
        self.assertEqual(saved["target_revision"], 0)
        self.assertEqual(saved["target_update_pending"]["status"], "interrupted")
        self.assertNotIn("Target update failed", saved.get("error", ""))

    def test_disparate_valid_sensors_use_pair_mean_warn_and_keep_recording(self):
        self.device.fixed_readings = [20., 32., 40., 70.]
        original_parameters = self.device.read_parameters()
        self.app.start(TARGETS)
        self.app.poll_once()
        # Temperature cools passively; the independent drying channel may run.
        self.assertEqual(self.device.disabled, [True, True, False, True])
        self.advance(1)
        state = self.app.state()
        self.assertTrue(state["recording"])
        self.assertTrue(state["control_running"])
        self.assertIsNone(state["error"])
        self.assertFalse(state["safety"]["emergency_latched"])
        for pair, mean, difference, phase in (("temperature", 26., 12., "passive_cooling"), ("humidity", 55., 30., "drying")):
            self.assertEqual(state["interlock"][pair]["mean_pv"], mean)
            self.assertEqual(state["interlock"][pair]["sensor_difference"], difference)
            self.assertIs(state["interlock"][pair]["difference_warning"], True)
            self.assertEqual(state["interlock"][pair]["phase"], phase)
        self.assertEqual([write for write in self.device.writes if write[0] == "out" and not write[2]],
                         [("out", 3, False)])
        for before, after in zip(original_parameters, self.device.read_parameters()):
            self.assertEqual({k: v for k, v in before.items() if k != "sp"},
                             {k: v for k, v in after.items() if k != "sp"})

        # A smaller gap clears the warning without changing the same pair means.
        self.device.fixed_readings = [26., 26., 55., 55.]
        self.advance(1)
        self.assertTrue(self.app.recording)
        self.assertEqual(self.device.disabled, [True, True, False, True])
        self.assertFalse(self.app.state()["interlock"]["temperature"]["difference_warning"])
        run_id = self.app.run["id"]
        self.app.stop(False)
        exported = self.app.export_json(run_id)
        self.assertEqual(exported["metadata"]["control_basis"], "pair_mean")
        self.assertEqual(exported["metadata"]["status"], "stopped")
        first, last = exported["samples"][0], exported["samples"][-1]
        self.assertEqual([first[f"pv{i}"] for i in range(1, 5)], [20., 32., 40., 70.])
        for pair, mean, difference in (("temperature", 26., 12.), ("humidity", 55., 30.)):
            self.assertEqual(first[pair + "_mean"], mean)
            self.assertEqual(first[pair + "_difference"], difference)
            self.assertIs(first[pair + "_difference_warning"], True)
            self.assertEqual(last[pair + "_mean"], mean)
            self.assertEqual(last[pair + "_difference"], 0.)
            self.assertIs(last[pair + "_difference_warning"], False)
        with (self.app.run_path(run_id) / "samples.csv").open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(float(rows[0]["temperature_mean"]), 26.)
        self.assertEqual(float(rows[0]["humidity_difference"]), 30.)
        self.assertEqual(rows[0]["temperature_difference_warning"], "True")
        self.assertEqual(rows[-1]["humidity_difference_warning"], "False")

    def test_invalid_sensor_still_stops_mean_control_and_exports_no_derived_sample(self):
        self.device.fixed_readings = [20., 32., 40., 70.]
        self.app.start(TARGETS)
        self.app.poll_once()
        self.assertTrue(self.app.recording)
        self.device.bad_sensor = True
        with self.assertLogs(level="ERROR"):
            self.app.poll_once()
        state = self.app.state()
        self.assertFalse(state["recording"])
        self.assertTrue(state["safety"]["emergency_latched"])
        self.assertTrue(state["safety"]["stop_confirmed"])
        self.assertTrue(all(self.device.disabled))
        self.assertIsNone(state["interlock"]["temperature"]["mean_pv"])
        exported = self.app.export_json(self.app.run["id"])
        self.assertEqual(exported["metadata"]["status"], "fault_stopped")
        self.assertIs(exported["samples"][-1]["valid"], False)
        for pair in ("temperature", "humidity"):
            for field in ("mean", "difference", "difference_warning"):
                self.assertIsNone(exported["samples"][-1][pair + "_" + field])

    def test_unbound_targets_are_rejected_without_writes(self):
        for bindings in (dict(temperature=False, humidity=True), dict(temperature=True, humidity=False), dict(temperature=False, humidity=False)):
            with self.assertRaises(ValueError):
                self.app.start(dict(TARGETS, bindings=bindings))
        self.assertEqual(self.device.writes, [])

    def test_temperature_only_keeps_humidity_sp_and_output_untouched(self):
        original_sp = list(self.device.sp)
        data = dict(TARGETS, setpoints=[25., 25., None, None])
        self.app.start(data)
        self.assertEqual(self.device.writes, [("out", i, True) for i in range(1, 5)] + [("sp", 1, 25.), ("sp", 2, 25.)])
        self.assertEqual(self.device.sp[2:], original_sp[2:])
        self.assertEqual(self.app.run["enabled_pairs"], dict(temperature=True, humidity=False))
        self.assertEqual(self.app.state()["interlock"]["humidity"]["phase"], "disabled")
        self.app.poll_once()
        self.assertEqual(self.device.disabled, [True, False, True, True])
        self.device.environment[1] = 90.
        self.advance(1)
        self.assertEqual(self.device.disabled[2:], [True, True])
        self.assertFalse(any(kind == "out" and channel in (3, 4) and not disabled for kind, channel, disabled in self.device.writes))
        self.assertIsNotNone(self.app.samples[-1]["pv3"])
        self.assertIsNotNone(self.app.samples[-1]["pv4"])
        run_id = self.app.run["id"]
        self.app.stop(False)
        exported = self.app.export_json(run_id)
        self.assertEqual(exported["metadata"]["setpoints"], [25., 25., None, None])
        self.assertEqual(exported["metadata"]["enabled_pairs"], dict(temperature=True, humidity=False))
        for sample in exported["samples"]:
            self.assertIs(sample["temperature_enabled"], True)
            self.assertIs(sample["humidity_enabled"], False)
            self.assertIsNotNone(sample["pv3"])
            self.assertIsNotNone(sample["pv4"])
        self.assertEqual(exported["samples"][0]["humidity_phase"], "disabled")
        with (self.app.run_path(run_id) / "samples.csv").open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertTrue(all(row["temperature_enabled"] == "True" and row["humidity_enabled"] == "False" for row in rows))

    def test_humidity_only_keeps_temperature_sp_and_output_untouched(self):
        original_sp = list(self.device.sp)
        self.app.start(dict(TARGETS, setpoints=[None, None, 55., 55.]))
        self.assertEqual(self.device.writes, [("out", i, True) for i in range(1, 5)] + [("sp", 3, 55.), ("sp", 4, 55.)])
        self.assertEqual(self.device.sp[:2], original_sp[:2])
        self.assertEqual(self.app.run["enabled_pairs"], dict(temperature=False, humidity=True))
        self.assertEqual(self.app.state()["interlock"]["temperature"]["phase"], "disabled")
        self.app.poll_once()
        self.assertEqual(self.device.disabled, [True, True, True, False])
        self.assertIsNotNone(self.app.samples[-1]["pv1"])
        self.assertIsNotNone(self.app.samples[-1]["pv2"])
        self.assertFalse(any(kind == "out" and channel in (1, 2) and not disabled for kind, channel, disabled in self.device.writes))

    def test_restart_other_group_does_not_add_delay_to_never_enabled_group(self):
        self.app.start(dict(TARGETS, setpoints=[25., 25., None, None]))
        self.app.poll_once()
        self.assertEqual(self.device.disabled, [True, False, True, True])
        first_id = self.app.run["id"]
        self.app.stop(False)
        self.assertTrue(all(self.device.disabled))
        self.assertEqual(self.device.writes[-4:], [("out", i, True) for i in range(1, 5)])
        self.app.reset_emergency()
        index = len(self.device.writes)
        self.app.start(dict(TARGETS, setpoints=[None, None, 55., 55.]))
        self.assertNotEqual(self.app.run["id"], first_id)
        self.assertEqual(self.device.writes[index:], [("out", i, True) for i in range(1, 5)] + [("sp", 3, 55.), ("sp", 4, 55.)])
        self.assertEqual(self.app.state()["interlock"]["humidity"]["remaining_s"], 0)
        self.app.poll_once()
        self.assertEqual(self.device.disabled, [True, True, True, False])
        self.assertEqual(self.app.run["enabled_pairs"], dict(temperature=False, humidity=True))

    def test_half_group_or_no_selected_group_is_rejected_before_writes(self):
        invalid = ([None] * 4, [25, None, 50, 50], [None, 25, 50, 50],
                   [25, 25, None, 50], [25, 25, 50, None],
                   [None, None, float("nan"), float("nan")], [float("inf")] * 2 + [None, None])
        for setpoints in invalid:
            with self.subTest(setpoints=setpoints):
                with self.assertRaises(ValueError):
                    self.app.start(dict(TARGETS, setpoints=setpoints))
        self.assertEqual(self.device.writes, [])

    def test_unselected_group_sensor_fault_still_stops_selected_group(self):
        self.app.start(dict(TARGETS, setpoints=[None, None, 55., 55.]))
        self.advance(180)
        self.assertEqual(self.device.disabled, [True, True, True, False])
        self.device.bad_sensor = True  # CH1 is not selected, but global health remains mandatory.
        self.app.poll_once()
        self.assertTrue(self.app.emergency.is_set())
        self.assertTrue(all(self.device.disabled))
        self.assertFalse(self.app.recording)

    def test_record_only_stop_is_rejected_to_keep_control_and_logging_together(self):
        self.app.start(TARGETS)
        before = list(self.device.writes)
        with self.assertRaises(ValueError):
            self.app.stop_recording()
        self.assertEqual(before, self.device.writes)
        self.assertTrue(self.app.recording)
        self.assertTrue(self.app.control_owned)

    def test_immediate_first_cycle_keeps_mutual_exclusion_and_reverse_buffer(self):
        self.app.start(dict(TARGETS, control_mode="hold"))
        self.app.poll_once()
        self.assertEqual(self.device.disabled, [True, False, True, False])
        self.assertEqual(self.app.samples[-1]["temperature_phase"], "heating")
        self.assertEqual(self.app.samples[-1]["humidity_phase"], "humidifying")
        self.device.environment = [25., 50.]
        self.advance(.1)
        self.assertTrue(all(self.device.disabled))
        self.assertEqual(self.app.samples[-1]["temperature_phase"], "buffer")
        self.device.environment = [26., 54.]
        self.advance(4.9)
        self.assertTrue(all(self.device.disabled))
        self.advance(.1)
        self.assertEqual(self.device.disabled, [True, True, False, True])
        self.assertEqual(self.app.samples[-1]["temperature_phase"], "passive_cooling")
        self.assertEqual(self.app.samples[-1]["humidity_phase"], "drying")

    def test_stop_failure_continues_all_channels_and_no_false_success(self):
        self.device.disabled = [False] * 4
        self.device.fail_stop = {1, 3}
        self.app.stop()
        self.assertEqual(self.device.writes, [("out", i, True) for i in range(1, 5)])
        self.assertFalse(self.app.stop_confirmed)
        self.assertEqual([r["confirmed"] for r in self.app.stop_results], [False, True, False, True])
        self.assertTrue(self.app.error)

    def test_start_partial_failure_latches_and_stops_all(self):
        self.device.fail_sp = 2
        with self.assertRaises(RuntimeError):
            self.app.start(TARGETS)
        self.assertTrue(self.app.emergency.is_set())
        self.assertFalse(self.app.recording)
        self.assertTrue(all(self.device.disabled))
        self.assertEqual([x[1] for x in self.device.writes if x[0] == "sp"], [1, 2])

    def test_sensor_fault_prevents_start_and_stops_active_run(self):
        self.device.bad_sensor = True
        with self.assertRaises(RuntimeError):
            self.app.start(TARGETS)
        self.assertEqual(self.device.writes, [])
        self.device.bad_sensor = False
        self.app.start(TARGETS)
        self.device.bad_sensor = True
        self.app.poll_once()
        self.assertTrue(self.app.emergency.is_set())
        self.assertTrue(all(self.device.disabled))
        self.assertFalse(self.app.recording)
        self.assertFalse(self.app.samples[-1]["valid"])

    def test_disk_failure_before_start_never_writes(self):
        with patch("server.dump_json", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.app.start(TARGETS)
        self.assertEqual(self.device.writes, [])

    def test_disk_failure_during_logging_warns_without_stopping_control(self):
        self.app.start(TARGETS)
        with patch.object(self.app, "_sample", side_effect=OSError("disk full")):
            self.app.poll_once()
        self.assertFalse(all(self.device.disabled))
        self.assertTrue(self.app.recording)
        self.assertFalse(self.app.emergency.is_set())
        self.assertIn("disk full", self.app.storage_warning)

    def test_poll_fault_preserves_detail_and_reports_confirmed_shutdown(self):
        self.app.start(TARGETS)
        original_read = self.device.read_snapshot
        failed = False
        detail = "Controller response timed out after 400 ms: no header"
        def fail_once():
            nonlocal failed
            if not failed:
                failed = True
                raise RuntimeError(detail)
            return original_read()
        with patch.object(self.device, "read_snapshot", side_effect=fail_once), self.assertLogs(level="ERROR") as logs:
            self.app.poll_once()
        state = self.app.state()
        self.assertTrue(state["safety"]["stop_confirmed"])
        self.assertTrue(state["safety"]["reset_allowed"])
        self.assertTrue(all(c["output_disabled"] for c in state["channels"]))
        self.assertIn(detail, state["error"])
        self.assertIn("confirmed off", state["error"])
        self.assertNotIn("state is unknown", state["error"])
        self.assertTrue(any(detail in log for log in logs.output))
        saved = self.app.export_json(self.app.run["id"])
        self.assertEqual(saved["metadata"]["status"], "fault_stopped")
        self.assertIn(detail, saved["metadata"]["error"])
        self.assertTrue(all(saved["samples"][-1][f"disabled{i}"] for i in range(1, 5)))
        before = list(self.device.writes)
        reset = self.app.reset_emergency()
        self.assertIsNone(reset["error"], "reset must clear the live error without waiting for another poll")
        self.assertFalse(reset["safety"]["emergency_latched"])
        self.assertEqual(before, self.device.writes, "reset must never enable outputs")
        historical = self.app.export_json(self.app.run["id"])
        self.assertIn(detail, historical["metadata"]["error"], "reset must preserve the saved failure cause")

    def test_poll_fault_does_not_claim_off_when_shutdown_is_unconfirmed(self):
        self.app.start(TARGETS)
        self.app.poll_once()
        self.assertFalse(self.device.disabled[1], "first poll should enable heating without a cold-start buffer")
        self.device.fail_stop = {2}
        original_read = self.device.read_snapshot
        failed = False
        def fail_once():
            nonlocal failed
            if not failed:
                failed = True
                raise RuntimeError("Injected response CRC mismatch")
            return original_read()
        with patch.object(self.device, "read_snapshot", side_effect=fail_once), self.assertLogs(level="ERROR"):
            self.app.poll_once()
        state = self.app.state()
        self.assertFalse(state["safety"]["stop_confirmed"])
        self.assertFalse(state["safety"]["reset_allowed"])
        self.assertIn("CRC mismatch", state["error"])
        self.assertIn("STOP NOT CONFIRMED", state["error"])
        self.assertNotIn("confirmed off", state["error"])
        self.assertEqual(self.app.run["status"], "fault_stopped_unconfirmed")
        with self.assertRaises(ValueError):
            self.app.reset_emergency()
        self.device.fail_stop.clear()

    def test_reset_never_enables_and_restart_preserves_remaining_off_interval(self):
        self.app.start(TARGETS)
        self.app.poll_once()
        self.assertEqual(self.device.disabled, [True, False, True, False])
        self.app.stop()
        self.advance(1)
        before = list(self.device.writes)
        self.app.reset_emergency()
        self.assertEqual(before, self.device.writes)
        self.assertTrue(all(self.device.disabled))
        with self.assertRaises(ValueError):
            self.app.enable_outputs()
        self.assertEqual(before, self.device.writes)
        self.app.start(TARGETS)
        self.assertTrue(all(self.device.disabled))
        self.assertEqual(self.app.state()["interlock"]["temperature"]["remaining_s"], 4)
        self.advance(3.999)
        self.assertTrue(all(self.device.disabled))
        self.advance(.001)
        self.assertEqual(self.device.disabled, [True, False, True, False])

    def test_failed_initial_disable_prevents_any_sp_or_enable_write(self):
        self.device.disabled[0] = False
        self.device.fail_stop = {1}
        with self.assertRaises(RuntimeError):
            self.app.start(TARGETS)
        self.assertTrue(self.app.emergency.is_set())
        self.assertFalse(self.app.recording)
        self.assertFalse(self.app.stop_confirmed)
        self.assertTrue(all(kind == "out" and value is True for kind, _, value in self.device.writes))

    def test_emergency_preempts_inflight_start(self):
        entered, release = threading.Event(), threading.Event()
        original = self.device.set_setpoint
        errors = []
        def blocking(channel, value):
            original(channel, value)
            if channel == 1:
                entered.set()
                release.wait(3)
        self.device.set_setpoint = blocking
        def start():
            try:
                self.app.start(TARGETS)
            except RuntimeError as exc:
                errors.append(str(exc))
        starter = threading.Thread(target=start)
        starter.start()
        self.assertTrue(entered.wait(2))
        stopper = threading.Thread(target=self.app.stop)
        stopper.start()
        self.assertTrue(self.app.emergency.wait(2))
        release.set()
        starter.join(5)
        stopper.join(5)
        self.assertFalse(starter.is_alive() or stopper.is_alive())
        self.assertEqual([x[1] for x in self.device.writes if x[0] == "sp"], [1])
        self.assertTrue(all(self.device.disabled))
        self.assertTrue(errors)
        self.assertFalse(self.app.recording)

    def test_reset_cannot_overtake_pending_emergency(self):
        entered, release = threading.Event(), threading.Event()
        original_stop = self.app._stop_hardware
        def blocking(reason):
            entered.set()
            release.wait(3)
            return original_stop(reason)
        self.app._stop_hardware = blocking
        stopper = threading.Thread(target=self.app.stop)
        stopper.start()
        self.assertTrue(entered.wait(2))
        with self.assertRaises(ValueError):
            self.app.reset_emergency()
        with self.assertRaises(ValueError):
            self.app.start(TARGETS)
        release.set()
        stopper.join(5)
        self.assertTrue(self.app.emergency.is_set())
        self.assertTrue(all(self.device.disabled))

    def test_sensor_fault_with_active_interlock_stops_all(self):
        self.app.start(TARGETS)
        self.advance(180)
        self.assertEqual(self.device.disabled, [True, False, True, False])
        self.device.bad_sensor = True
        self.app.poll_once()
        self.assertTrue(all(self.device.disabled))
        self.assertTrue(self.app.emergency.is_set())
        self.assertFalse(self.app.recording)
        self.assertFalse(self.app.samples[-1]["valid"])

    def test_stop_never_rearms_on_later_ticks(self):
        self.app.start(TARGETS)
        self.advance(180)
        self.app.stop()
        before = list(self.device.writes)
        self.app.reset_emergency()
        self.advance(360)
        self.assertTrue(all(self.device.disabled))
        self.assertFalse(self.app.control_owned)
        self.assertEqual(before, self.device.writes)

    def test_idle_monitor_re_disables_external_enable_and_keeps_lock(self):
        self.app.stop()
        self.assertTrue(self.app.stop_confirmed)
        before = len(self.device.writes)
        self.device.disabled[0] = False  # Simulate a separate device-panel action.
        self.app.poll_once()
        self.assertEqual(self.device.writes[before:], [("out", i, True) for i in range(1, 5)])
        self.assertTrue(all(self.device.disabled))
        self.assertTrue(self.app.stop_confirmed)
        self.assertTrue(all(r["confirmed"] for r in self.app.stop_results))
        self.assertTrue(self.app.emergency.is_set())
        self.assertIn("idle output", self.app.error)

    def test_startup_connect_sends_only_four_disable_commands(self):
        serial = FakeSerialController()
        factory = FakeSerialFactory(serial)
        self.app.factory = factory
        original_sp = list(serial.sp)
        state = self.app.connect_and_stop()
        self.assertEqual(factory.calls, [dict(port="COM3", baudrate=9600, address=1)])
        self.assertEqual(serial.writes, [("out", i, True) for i in range(1, 5)])
        self.assertEqual(serial.sp, original_sp)
        self.assertTrue(state["connected"])
        self.assertEqual(state["mode"], "serial")
        self.assertIs(self.app.controller, serial)
        self.assertTrue(self.app.stop_confirmed)
        self.assertTrue(self.app.readback_verified)
        self.assertTrue(self.app.idle_safe_monitor)
        self.assertFalse(self.app.control_owned)
        self.assertFalse(self.app.emergency.is_set())
        self.assertEqual(state["safety"]["stop_results"], [])

    def test_serial_restart_restores_future_cooldown_without_changing_sp(self):
        directory = Path(self.temp.name) / "future-cooldown"
        directory.mkdir()
        wall = 1_800_000_000.
        (directory / "cooldowns.json").write_text(json.dumps({
            "serial:COM3:1": {"temperature": wall + 60, "humidity": wall - 10}
        }), encoding="utf-8")
        serial = FakeSerialController()
        serial.disabled = [True] * 4
        reopened = None
        try:
            with patch("server.time.time", return_value=wall):
                reopened = Dashboard(directory, factory=FakeSerialFactory(serial))
                reopened.supervisor.clock = self.clock
                original_sp = list(serial.sp)
                reopened.connect_and_stop()
                self.assertEqual(serial.sp, original_sp)
                self.assertEqual(serial.writes, [("out", i, True) for i in range(1, 5)])
                reopened.start(dict(TARGETS, setpoints=[25., 25., None, None]))
                state = reopened.state()["interlock"]
                self.assertEqual(state["temperature"]["remaining_s"], 5)
                self.assertEqual(state["temperature"]["phase"], "buffer")
                self.assertEqual(state["humidity"]["phase"], "disabled")
                self.clock_now += 4.999
                reopened.poll_once()
                self.assertTrue(all(serial.disabled))
                self.clock_now += .001
                reopened.poll_once()
                self.assertEqual(serial.disabled, [True, False, True, True])
        finally:
            if reopened:
                reopened.close()

    def test_expired_serial_journal_cannot_prove_new_handle_off_history(self):
        directory = Path(self.temp.name) / "expired-cooldown"
        directory.mkdir()
        wall = 1_800_000_000.
        (directory / "cooldowns.json").write_text(json.dumps({
            "serial:COM3:1": {"temperature": wall - 1, "humidity": wall - 120}
        }), encoding="utf-8")
        serial = FakeSerialController()
        serial.disabled = [True] * 4
        reopened = None
        try:
            with patch("server.time.time", return_value=wall):
                reopened = Dashboard(directory, factory=FakeSerialFactory(serial))
                reopened.supervisor.clock = self.clock
                original_sp = list(serial.sp)
                reopened.connect_and_stop()
                self.assertEqual(serial.sp, original_sp)
                self.assertEqual(serial.writes, [("out", i, True) for i in range(1, 5)])
                reopened.start(dict(TARGETS, setpoints=[25., 25., None, None]))
                self.assertEqual(reopened.state()["interlock"]["temperature"]["remaining_s"], 0)
                self.assertEqual(reopened.state()["interlock"]["temperature"]["phase"], "idle")
                reopened.poll_once()
                self.assertTrue(all(serial.disabled))
                self.assertEqual(reopened.state()["interlock"]["temperature"]["remaining_s"], 5.)
                self.clock_now += 5.
                reopened.poll_once()
                self.assertEqual(serial.disabled, [True, False, True, True])
        finally:
            if reopened:
                reopened.close()

    def test_confirmed_stop_saves_pair_cooldown_for_next_process(self):
        serial = FakeSerialController()
        serial.disabled = [True] * 4
        self.app.factory = FakeSerialFactory(serial)
        self.app.connect_and_stop()
        self.app.start(dict(TARGETS, setpoints=[25., 25., None, None]))
        self.clock_now += 5.  # New serial handle needs its fresh confirmed-OFF floor.
        self.app.poll_once()
        self.assertEqual(serial.disabled, [True, False, True, True])
        wall = 1_800_000_000.
        with patch("server.time.time", return_value=wall):
            self.app.stop(False)
        records = json.loads((Path(self.temp.name) / "cooldowns.json").read_text(encoding="utf-8"))
        self.assertEqual(records["serial:COM3:1"]["temperature"], wall + 5)
        self.assertEqual(records["serial:COM3:1"]["humidity"], wall)
        # A repeated stop must not restart the full interval.
        self.clock_now += 1
        with patch("server.time.time", return_value=wall + 1):
            self.app.stop(False)
        repeated = json.loads((Path(self.temp.name) / "cooldowns.json").read_text(encoding="utf-8"))
        self.assertEqual(repeated["serial:COM3:1"]["temperature"], wall + 5)

    def test_startup_safe_off_precedes_blocked_audit_and_history_io(self):
        history = Path(self.temp.name) / "20260101-000000-abcdef"
        history.mkdir()
        (history / "run.json").write_text(json.dumps(dict(
            id=history.name, status="stopped", started_at="2026-01-01T00:00:00Z"
        )), encoding="utf-8")
        original_open = Path.open
        for disk_file in ("audit.jsonl", "run.json"):
            with self.subTest(blocked_file=disk_file):
                serial = FakeSerialController()
                self.app.factory = FakeSerialFactory(serial)
                entered, release = threading.Event(), threading.Event()
                errors, results = [], []
                def blocked_open(path, *args, **kwargs):
                    if threading.current_thread() is worker and path.name == disk_file:
                        entered.set()
                        release.wait(5)
                    return original_open(path, *args, **kwargs)
                def connect():
                    try:
                        results.append(self.app.connect_and_stop())
                    except Exception as exc:
                        errors.append(exc)
                worker = threading.Thread(target=connect, name="startup-blocked-disk")
                with patch.object(Path, "open", blocked_open):
                    worker.start()
                    try:
                        self.assertTrue(entered.wait(2), "test did not reach the requested disk operation")
                        self.assertTrue(worker.is_alive(), "disk operation was not blocked")
                        # Same startup thread is paused inside the real file API:
                        # these commands and their readback cannot occur later.
                        self.assertEqual(serial.writes, [("out", i, True) for i in range(1, 5)])
                        self.assertTrue(all(serial.disabled))
                        self.assertTrue(self.app.stop_confirmed)
                    finally:
                        release.set()
                        worker.join(5)
                self.assertFalse(worker.is_alive())
                self.assertEqual(errors, [])
                self.assertEqual(len(results), 1)
                self.assertTrue(results[0]["safety"]["readback_verified"])

    def test_rejected_startup_connection_preserves_active_preview_identity(self):
        factory = FakeSerialFactory(FakeSerialController())
        self.app.factory = factory
        self.app.start(TARGETS)
        with self.assertRaises(ValueError):
            self.app.connect_and_stop()
        self.assertEqual(factory.calls, [])
        self.assertEqual(self.app.mode, "simulation")
        self.assertIs(self.app.controller, self.device)
        self.assertTrue(self.app.connected)
        self.assertTrue(self.app.recording)

    def test_startup_partial_disable_failure_latches_start_and_reset(self):
        serial = FakeSerialController()
        serial.fail_stop = {2}
        self.app.factory = FakeSerialFactory(serial)
        with self.assertRaises(RuntimeError):
            self.app.connect_and_stop()
        self.assertEqual(serial.writes, [("out", i, True) for i in range(1, 5)])
        self.assertEqual(serial.disabled, [True, False, True, True])
        self.assertTrue(self.app.emergency.is_set())
        self.assertTrue(self.app.control_owned)
        self.assertFalse(self.app.stop_confirmed)
        self.assertFalse(self.app.readback_verified)
        before = list(serial.writes)
        with self.assertRaises(ValueError):
            self.app.start(TARGETS)
        with self.assertRaises(ValueError):
            self.app.reset_emergency()
        self.assertEqual(serial.writes, before)

    def test_startup_open_or_read_failure_stays_serial_disconnected(self):
        for failure in ("open", "first-read", "second-read"):
            serial = FakeSerialController()
            serial.fail_connect = failure == "open"
            serial.fail_read_at = {"first-read": 1, "second-read": 2}.get(failure)
            self.app.factory = FakeSerialFactory(serial)
            with self.assertRaises(OSError):
                self.app.connect_and_stop()
            self.assertEqual(self.app.mode, "serial")
            self.assertFalse(self.app.connected)
            self.assertFalse(self.app.readback_verified)
            self.assertFalse(self.app.idle_safe_monitor)
            self.assertEqual(serial.writes, [])
            self.assertGreaterEqual(serial.close_calls, 1)
            self.assertIsNot(self.app.controller, self.device)
            with self.assertRaises(ValueError):
                self.app.start(TARGETS)

    def test_same_device_safe_reconnect_recovers_then_allows_reset(self):
        failed, recovered = FakeSerialController(), FakeSerialController()
        failed.fail_stop = {1}
        factory = FakeSerialFactory(failed, recovered)
        self.app.factory = factory
        with self.assertRaises(RuntimeError):
            self.app.connect_and_stop()
        self.assertTrue(self.app.control_owned)
        self.assertTrue(self.app.emergency.is_set())
        self.app.connect_and_stop(dict(port="COM3", baudrate=9600, address=1))
        self.assertEqual(len(factory.calls), 2)
        self.assertGreaterEqual(failed.close_calls, 1)
        self.assertIs(self.app.controller, recovered)
        self.assertTrue(self.app.stop_confirmed)
        self.assertFalse(self.app.control_owned)
        self.assertTrue(self.app.emergency.is_set(), "reconnection must not silently clear the stop lock")
        self.assertTrue(self.app.readback_verified)
        self.app.reset_emergency()
        self.assertFalse(self.app.emergency.is_set())
        self.assertTrue(all(recovered.disabled))
        self.assertEqual(recovered.writes, [("out", i, True) for i in range(1, 5)])

    def test_unconfirmed_stop_blocks_switch_to_different_device(self):
        failed = FakeSerialController()
        failed.fail_stop = {1}
        factory = FakeSerialFactory(failed)
        self.app.factory = factory
        with self.assertRaises(RuntimeError):
            self.app.connect_and_stop()
        before = list(failed.writes)
        for connection in (dict(port="COM4", address=1), dict(port="COM3", address=2)):
            with self.assertRaises(ValueError):
                self.app.connect_and_stop(connection)
            self.assertIs(self.app.controller, failed)
            self.assertEqual((self.app.port, self.app.address), ("COM3", 1))
            self.assertTrue(self.app.control_owned)
            self.assertTrue(self.app.emergency.is_set())
            self.assertEqual(failed.close_calls, 0)
            self.assertEqual(failed.writes, before)
        self.assertEqual(len(factory.calls), 1)

    def test_failed_idle_safety_stop_cannot_abandon_previous_controller(self):
        serial = FakeSerialController()
        factory = FakeSerialFactory(serial, FakeSerialController())
        self.app.factory = factory
        self.app.connect_and_stop()
        self.assertFalse(self.app.control_owned)
        serial.disabled[0] = False
        serial.fail_stop = {1}
        self.app.poll_once()
        self.assertFalse(self.app.stop_confirmed)
        self.assertTrue(self.app.emergency.is_set())
        with self.assertRaises(ValueError):
            self.app.connect_and_stop(dict(port="COM4", address=1))
        self.assertIs(self.app.controller, serial)
        self.assertEqual((self.app.port, self.app.address), ("COM3", 1))
        self.assertEqual(len(factory.calls), 1)
        self.assertEqual(serial.close_calls, 0)

    def test_normal_stop_during_tick_keeps_stopped_status_without_sampling_fault(self):
        self.app.start(TARGETS)
        self.clock_now += 180
        entered, release = threading.Event(), threading.Event()
        original_read = self.device.read_snapshot
        thread_errors = []
        def read():
            result = original_read()
            if threading.current_thread().name == "tick-read":
                entered.set()
                release.wait(3)
            return result
        self.device.read_snapshot = read
        def run(action):
            try:
                action()
            except Exception as exc:
                thread_errors.append(exc)
        poller = threading.Thread(target=lambda: run(self.app.poll_once), name="tick-read")
        stopper = threading.Thread(target=lambda: run(lambda: self.app.stop(False)))
        poller.start()
        try:
            self.assertTrue(entered.wait(2))
            stopper.start()
            self.assertTrue(self.app.emergency.wait(2))
        finally:
            release.set()
            poller.join(5)
            if stopper.ident is not None:
                stopper.join(5)
        self.assertFalse(poller.is_alive() or stopper.is_alive())
        self.assertEqual(thread_errors, [])
        self.assertTrue(all(self.device.disabled))
        self.assertFalse(self.app.recording)
        self.assertEqual(self.app.run["status"], "stopped")
        self.assertNotIn("Sampling failed", self.app.error or "")
        self.assertFalse(any("Sampling failed" in e["message"] for e in self.app.events))
        exported = self.app.export_json(self.app.run["id"])
        self.assertEqual(exported["metadata"]["status"], "stopped")

    def test_disk_writer_does_not_block_hardware_stop(self):
        self.app.start(TARGETS)
        entered, release, stopped = threading.Event(), threading.Event(), threading.Event()
        original_dump = __import__("server").dump_json
        original_stop = self.device.set_output_disabled
        def blocked_dump(path, data):
            if threading.current_thread().name == "slow-disk":
                entered.set()
                release.wait(3)
            return original_dump(path, data)
        def stop(channel, disabled):
            original_stop(channel, disabled)
            if channel == 4 and disabled:
                stopped.set()
        self.device.set_output_disabled = stop
        with patch("server.dump_json", side_effect=blocked_dump):
            poller = threading.Thread(target=self.app.poll_once, name="slow-disk")
            poller.start()
            self.assertTrue(entered.wait(2))
            stopper = threading.Thread(target=self.app.stop)
            stopper.start()
            self.assertTrue(stopped.wait(2), "hardware stop waited for filesystem I/O")
            self.assertTrue(all(self.device.disabled))
            release.set()
            poller.join(5)
            stopper.join(5)
            self.assertFalse(poller.is_alive() or stopper.is_alive())

    def test_restart_marks_recording_interrupted_without_reconnecting(self):
        self.app.start(TARGETS)
        other = Dashboard(self.temp.name)
        self.assertEqual(other.runs()[0]["status"], "interrupted")
        self.assertEqual(other.mode, "simulation")
        other.close()

    def test_path_traversal_is_rejected(self):
        with self.assertRaises(ValueError):
            self.app.export_json("../../secret")


if __name__ == "__main__":
    unittest.main()
