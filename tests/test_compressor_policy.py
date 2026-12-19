"""Compressor policy tests use only fake controllers, never serial hardware."""
import copy
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from interlock import InterlockSupervisor, InterlockFault
from server import Dashboard
from test_interlock import Clock, FakeController
from test_dashboard import SpyController


class CompressorPolicyTests(unittest.TestCase):
    def make_guard(self, engine="software", mode="hold", target=25., operation="experiment"):
        clock, device = Clock(), FakeController()
        guard = InterlockSupervisor(clock=clock)
        guard.restore_output_off_ages(dict.fromkeys(range(1, 5), 3600.))
        device.values(30., 30., 50., 50.)
        targets = [target, target, None, None]
        guard.prepare(device, targets, now=0., mode=mode, control_engine=engine,
                      operating_setpoints=targets, operation=operation)
        for channel in device.channels[:2]:
            channel["sp"] = target
        guard.arm(device, now=0.)
        return clock, device, guard

    def test_all_experiment_engines_and_modes_forbid_compressor(self):
        for engine in ("legacy", "classic", "software"):
            for mode in ("single", "hold"):
                with self.subTest(engine=engine, mode=mode):
                    clock, device, guard = self.make_guard(engine, mode)
                    for t in range(1, 61):
                        clock.now = t
                        guard.tick(device, now=t)
                    self.assertNotIn((1, False), device.writes)
                    self.assertTrue(device.channels[0]["output_disabled"])

    def test_classic_heating_feedback_ignores_opposite_sensor_request(self):
        clock, device, guard = self.make_guard("classic", target=25.)
        device.values(35., 20., 50., 50.)
        clock.now = 1.
        guard.tick(device, now=1.)
        self.assertEqual(guard.pairs[0].active_channel, 2)
        self.assertNotIn((1, False), device.writes)
        self.assertEqual(guard.pairs[0].feedback_channel, 2)

    def test_single_passive_target_crossing_never_reheats(self):
        for engine in ("classic", "software"):
            clock, device, guard = self.make_guard(engine, "single")
            clock.now = 1.
            guard.tick(device, now=1.)
            device.values(24.5, 24.5, 50., 50.)
            clock.now = 2.
            guard.tick(device, now=2.)
            self.assertTrue(guard.pairs[0].reached)
            self.assertFalse(any(not off for _, off in device.writes))

    def test_final_enable_gate_rejects_compressor_during_experiment(self):
        clock, device, guard = self.make_guard()
        clock.now = 500.
        with self.assertRaisesRegex(InterlockFault, "forbidden"):
            guard._call(device, "set_output_disabled", 1, False)
        self.assertNotIn((1, False), device.writes)

    def test_standalone_cooling_only_ch1_target_stops_and_timer_survives_reset(self):
        clock, device, guard = self.make_guard(mode="single", operation="cooling")
        clock.now = 299.
        guard.tick(device, now=299.)
        self.assertNotIn((1, False), device.writes)
        clock.now = 300.
        guard.tick(device, now=300.)
        self.assertEqual(guard.pairs[0].active_channel, 1)
        self.assertEqual([i for i, off in device.writes if not off], [1])
        device.values(24.9, 24.9, 50., 50.)
        clock.now = 301.
        guard.tick(device, now=301.)
        self.assertTrue(all(c["output_disabled"] for c in device.channels))
        self.assertTrue(guard.snapshot(301.)["completed"])
        self.assertEqual(guard.compressor_state(301.)["remaining_s"], 300.)
        guard.reset()
        guard.bind_device(("serial", "COM99", 1))
        self.assertGreaterEqual(guard.compressor_state(301.)["remaining_s"], 300.)

    def test_observed_firmware_output_drop_ends_one_shot(self):
        clock, device, guard = self.make_guard(mode="single", operation="cooling")
        device.channels[0]["output"] = 100.
        clock.now = 300.
        guard.tick(device, now=300.)
        device.channels[0]["output"] = 0.
        clock.now = 301.
        guard.tick(device, now=301.)
        self.assertEqual(guard.cooling_end_reason, "compressor_output_stopped")
        self.assertTrue(device.channels[0]["output_disabled"])
        self.assertEqual(guard.compressor_state(301.)["remaining_s"], 300.)

    def test_failed_enable_ack_still_earns_full_restart_protection(self):
        clock, device, guard = self.make_guard(mode="single", operation="cooling")
        device.fail = (1, False)
        clock.now = 300.
        with self.assertRaises(InterlockFault):
            guard.tick(device, now=300.)
        guard.reset()
        guard.quiesce(device.read_snapshot(), now=301.)
        self.assertEqual(guard.compressor_state(301.)["remaining_s"], 300.)

    def test_dedicated_session_logging_stop_and_restart_rejection(self):
        with tempfile.TemporaryDirectory() as directory:
            dashboard = Dashboard(directory)
            device = SpyController()
            device.fixed_readings = [40., 40., 50., 50.]
            dashboard.controller = device
            dashboard._accept(device.read_snapshot())
            original_sp, original_hy = list(device.sp), list(device.hy)
            try:
                with self.assertRaisesRegex(ValueError, "restart protection"):
                    dashboard.start_cooling(dict(temperature=25.))
                dashboard.supervisor.compressor_blocked_until = 0.
                dashboard.supervisor.invalidate_output_off_proof()  # Explicit long-OFF fake fixture.
                dashboard.supervisor.restore_output_off_ages(dict.fromkeys(range(1, 5), 3600.))
                dashboard.start_cooling(dict(temperature=25.))
                self.assertEqual(dashboard.run["operation"], "cooling")
                self.assertEqual(device.hy, original_hy)
                self.assertEqual(device.sp[1:], original_sp[1:])
                dashboard.poll_once()
                self.assertEqual([channel for kind, channel, value in device.writes if kind == "out" and value is False], [1])
                self.assertEqual(dashboard.samples[-1]["operation"], "cooling")
                with self.assertRaisesRegex(ValueError, "standalone cooling"):
                    dashboard.update_targets(dict(setpoints=[20., 20., None, None]))
                with self.assertRaisesRegex(ValueError, "run is active"):
                    dashboard.start(dict(setpoints=[70., 70., None, None]))
                device.fixed_readings = [24.9, 24.9, 50., 50.]
                dashboard.poll_once()
                self.assertFalse(dashboard.recording)
                self.assertTrue(dashboard.stop_confirmed)
                self.assertFalse(dashboard.emergency.is_set())
                self.assertEqual(device.sp, original_sp)
                self.assertEqual(device.hy, original_hy)
                self.assertGreater(dashboard.state()["compressor"]["remaining_s"], 295.)
                saved = json.loads((Path(directory) / "cooldowns.json").read_text())
                self.assertIn("compressor", next(iter(saved.values())))
                with self.assertRaisesRegex(ValueError, "restart protection"):
                    dashboard.start_cooling(dict(temperature=20.))
            finally:
                dashboard.close()

    def test_new_process_expired_journal_cannot_bypass_unknown_off_time(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "cooldowns.json").write_text(json.dumps({"simulation:COM3:1": {"compressor": 1.}}))
            dashboard = Dashboard(directory)
            try:
                self.assertGreater(dashboard.state()["compressor"]["remaining_s"], 295.)
                with self.assertRaisesRegex(ValueError, "restart protection"):
                    dashboard.start_cooling(dict(temperature=15.))
            finally:
                dashboard.close()


if __name__ == "__main__":
    unittest.main()
