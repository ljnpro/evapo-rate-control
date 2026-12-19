"""Per-actuator OFF entry protection; every controller is a fake, never a port."""
import json
import copy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_interlock import Clock, FakeController, InterlockFault, InterlockInterrupted
from interlock import InterlockSupervisor
from server import Dashboard
from test_dashboard import FakeSerialController, FakeSerialFactory, TARGETS
from test_discovery import FakeKCM, port
from test_enable_deferral import DeferredController


class OutputOffFloorTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.stopped = False
        self.device = FakeController()
        self.guard = InterlockSupervisor(lambda: self.stopped, clock=self.clock)

    def at(self, stamp, method, *args, **kwargs):
        self.clock.now = float(stamp)
        return method(*args, now=float(stamp), **kwargs)

    def ready(self, *, known=False, engine="legacy", humidity=60.):
        if known:
            self.guard.restore_output_off_ages(dict.fromkeys(range(1, 5), 3600.))
        self.device.values(24., 24., humidity, humidity)
        targets = [25., 25., 50., 50.]
        self.at(0, self.guard.prepare, self.device, targets, mode="hold", control_engine=engine,
                operating_setpoints=targets)
        self.at(0, self.guard.arm, self.device)

    def enabled(self):
        return [c["id"] for c in self.device.channels if not c["output_disabled"]]

    def test_unknown_startup_proves_off_then_applies_only_actuator_floors(self):
        self.ready()
        self.at(0, self.guard.tick, self.device)
        self.assertEqual(self.enabled(), [])
        self.assertEqual(self.guard.snapshot(0)["temperature"]["remaining_s"], 5.)
        self.assertEqual(self.guard.snapshot(0)["humidity"]["remaining_s"], 10.)
        self.at(4.999, self.guard.tick, self.device)
        self.assertEqual(self.enabled(), [])
        self.at(5., self.guard.tick, self.device)
        self.assertEqual(self.enabled(), [2])
        self.at(9.999, self.guard.tick, self.device)
        self.assertEqual(self.enabled(), [2])
        self.at(10., self.guard.tick, self.device)
        self.assertEqual(self.enabled(), [2, 3])

    def test_mist_floor_is_five_seconds_not_ten(self):
        self.ready(humidity=40.)
        self.at(4.999, self.guard.tick, self.device)
        self.assertEqual(self.enabled(), [])
        self.at(5., self.guard.tick, self.device)
        self.assertEqual(self.enabled(), [2, 4])

    def test_known_long_off_has_no_new_start_buffer_and_repeated_proof_never_restarts(self):
        self.ready(known=True)
        before = self.guard.confirmed_output_off_ages(0)
        for stamp in (0., 2., 4.):
            self.clock.now = stamp
            self.guard.observe_outputs(self.device.read_snapshot())
        self.assertEqual(self.guard.confirmed_output_off_ages(4)[3], before[3]+4.)
        self.at(4, self.guard.tick, self.device)
        self.assertEqual(self.enabled(), [2, 3])

    def test_stop_start_reset_and_repeated_stop_preserve_dry_off_clock(self):
        self.ready(known=True)
        self.at(0, self.guard.tick, self.device)
        for c in self.device.channels:
            c["output_disabled"] = True
        self.guard.reset()
        self.at(1, self.guard.quiesce, self.device.read_snapshot())
        self.at(4, self.guard.quiesce, self.device.read_snapshot())
        self.at(6, self.guard.prepare, self.device, [25, 25, 50, 50], mode="hold")
        self.at(6, self.guard.arm, self.device)
        self.at(6, self.guard.tick, self.device)
        self.assertEqual(self.enabled(), [2])
        self.assertEqual(self.guard.output_off_remaining(3, 6), 5.)
        self.at(10.999, self.guard.tick, self.device)
        self.assertEqual(self.enabled(), [2])
        self.at(11., self.guard.tick, self.device)
        self.assertEqual(self.enabled(), [2, 3])

    def test_suspend_blank_readd_and_same_identity_return_cannot_refund_dry_floor(self):
        self.ready(known=True)
        self.at(0, self.guard.tick, self.device)
        self.at(1, self.guard.suspend_pairs, self.device, {"humidity"})
        self.at(1, self.guard.reconfigure, self.device, [25, 25, None, None], {"humidity"})
        self.at(6, self.guard.suspend_pairs, self.device, {"humidity"})
        self.at(6, self.guard.reconfigure, self.device, [25, 25, 50, 50], {"humidity"})
        self.at(6, self.guard.tick, self.device)
        self.assertEqual(self.enabled(), [2])
        self.guard.bind_device(("another",))
        self.guard.bind_device(("default",))
        self.assertEqual(self.guard.output_off_remaining(3, 7), 4.)
        self.assertEqual(self.guard.confirmed_output_off_ages(7)[3], 6.)

    def test_unavailable_hardware_floor_observes_idle_without_unpaid_credit_or_integral(self):
        self.ready(engine="software")
        controls = [pair.control for pair in self.guard.pairs]
        for c in controls:
            c.integral, c.credit = .17, .31
        for t in (0., 1., 2., 3., 4.):
            self.at(t, self.guard.tick, self.device)
            for c in controls:
                self.assertEqual((c.integral, c.credit), (.17, .31))
                self.assertEqual(c.last_time, t)
        self.assertEqual(self.enabled(), [])
        self.assertTrue(controls[1].response_model.environment_samples)

    def test_subthreshold_blocked_demand_cannot_bank_unpaid_credit(self):
        self.ready(engine="software", humidity=50.)
        c = self.guard.pairs[1].control
        c.integral, c.credit = .17, .31
        def pending_demand(**kwargs):
            c.integral += .2; c.credit += .1
            c.last_time, c.last_pv = kwargs["now"], kwargs["pv"]
            return dict(requested_direction=0, demand=-.1)
        c.step = pending_demand
        for t in (0., 1., 2.):
            self.at(t, self.guard.tick, self.device)
            self.assertEqual((c.integral, c.credit), (.17, .31))
            self.assertEqual(c.last_time, t)
        self.assertEqual(c.diagnostics["decision"], "minimum_output_off")

    def test_forecast_sign_change_or_allocator_override_rolls_back_directional_debit_atomically(self):
        self.ready(known=True, engine="software", humidity=49.9)
        c = self.guard.pairs[1].control
        # Raw humidity asks for available mist, but a forecast/allocator can
        # choose the pump whose fresh confirmed OFF floor has not elapsed.
        self.guard._off_since[3] = None
        self.guard.observe_outputs(self.device.read_snapshot())
        original = dict(integral=.17, credit=-.8, credit_direction=1,
                        direction_credits={1: -.8, -1: -.3})
        for key, value in original.items():
            setattr(c, key, dict(value) if isinstance(value, dict) else value)
        for demand, requested in ((-.1, 0), (.1, -1)):
            with self.subTest(demand=demand, requested=requested):
                def incompatible_allocation(**kwargs):
                    c.direction_credits[c.credit_direction] = c.credit
                    c.credit_direction = -1
                    c.credit = .9
                    c.direction_credits[-1] = c.credit
                    c.integral = .6
                    c.last_time, c.last_pv = kwargs["now"], kwargs["pv"]
                    c.diagnostics.update(integral=c.integral, pulse_credit_s=c.credit)
                    return dict(requested_direction=requested, demand=demand)
                c.step = incompatible_allocation
                self.at(5, self.guard.tick, self.device)
                self.assertEqual({key: getattr(c, key) for key in original}, original)
                self.assertEqual(c.diagnostics["integral"], original["integral"])
                self.assertEqual(c.diagnostics["pulse_credit_s"], original["credit"])
                self.assertEqual(c.last_time, 5.)
                self.assertTrue(self.device.channels[2]["output_disabled"])
                self.assertEqual(self.guard.snapshot(5.)["humidity"]["remaining_s"], 5.)

    def test_falling_raw_rh_above_goal_can_select_eligible_mist_while_dry_floor_remains(self):
        self.ready(known=True, engine="software", humidity=50.1)
        c = self.guard.pairs[1].control
        c.target = 50.; c.last_time = 4.; c.last_pv = 50.3
        c.slope = -.1; c.credit = 3.; c.prior_direction = 1
        c.last_transition = -50.
        c.response_model.history = [(-50., 4., 0, 0., 0)]
        c.response_model.last_observation = (4., 0, 0., 0)
        self.guard._off_since[3] = 0.
        # This is an actual policy decision, including its raw/tail/coast guards.
        decision = copy.deepcopy(c).step(now=5., pv=50.1, target=50., active_direction=0,
            reported_output=0., mode="hold", identification_allowed=False)
        self.assertEqual(decision["requested_direction"], 1)
        self.assertLess(decision["predicted_pv"], 50.)
        self.assertEqual(self.guard.output_off_remaining(3, 5.), 5.)
        self.assertEqual(self.guard.output_off_remaining(4, 5.), 0.)
        self.at(5., self.guard.tick, self.device)
        self.assertFalse(self.device.channels[3]["output_disabled"])
        self.assertTrue(self.device.channels[2]["output_disabled"])

    def test_allocation_rollback_keeps_older_policy_missing_fields_compatible(self):
        self.ready(known=True, engine="software", humidity=49.9)
        c = self.guard.pairs[1].control
        c.integral, c.credit = .17, -.8
        for field in ("credit_direction", "direction_credits"):
            if hasattr(c, field):delattr(c, field)
        self.guard._off_since[3] = None
        self.guard.observe_outputs(self.device.read_snapshot())
        def step(**kwargs):
            c.credit_direction = -1; c.direction_credits = {-1: .9}
            c.integral, c.credit = .6, .9
            return dict(requested_direction=-1, demand=-.1)
        c.step = step
        self.at(5, self.guard.tick, self.device)
        self.assertEqual((c.integral, c.credit), (.17, -.8))
        self.assertFalse(hasattr(c, "credit_direction"))
        self.assertFalse(hasattr(c, "direction_credits"))

    def test_lost_enable_safe_off_reconciliation_starts_new_pump_floor(self):
        self.device = DeferredController()
        self.ready(known=True)
        self.device.defer_channel = 3
        self.at(0, self.guard.tick, self.device)
        self.assertEqual(self.enabled(), [2])
        self.assertEqual(self.guard.output_off_remaining(3, 0), 10.)
        self.device.defer_channel = None
        self.at(5, self.guard.tick, self.device)
        self.assertEqual(self.enabled(), [2])
        self.at(10, self.guard.tick, self.device)
        self.assertEqual(self.enabled(), [2, 3])

    def test_off_is_immediate_and_stop_during_read_prevents_enable(self):
        self.ready(known=True)
        self.at(0, self.guard.tick, self.device)
        self.device.values(25., 25., 50., 50.)
        self.at(.1, self.guard.tick, self.device)
        self.assertEqual(self.enabled(), [])
        self.device.values(24., 24., 60., 60.)
        before = list(self.device.writes)
        self.device.after_read = lambda: setattr(self, "stopped", True)
        with self.assertRaises(InterlockInterrupted):
            self.at(20, self.guard.tick, self.device)
        self.assertEqual(self.device.writes, before)

    def test_possible_enable_invalidates_previous_proof_until_fresh_off(self):
        self.ready(known=True)
        self.device.fail = (3, False)
        with self.assertRaises(InterlockFault):
            self.at(0, self.guard.tick, self.device)
        self.assertIsNone(self.guard.confirmed_output_off_ages(0)[3])
        for c in self.device.channels:
            c["output_disabled"] = True
        self.at(1, self.guard.quiesce, self.device.read_snapshot())
        self.assertEqual(self.guard.output_off_remaining(3, 1), 10.)

    def test_shorter_import_cannot_refund_known_off_clock(self):
        self.ready()
        self.guard.restore_output_off_ages({3: 1000.}, now=2)
        self.assertEqual(self.guard.output_off_remaining(3, 2), 8.)


class SerialRestartFloorTests(unittest.TestCase):
    def test_reopen_same_port_discards_old_off_proof_without_identity_claim(self):
        with tempfile.TemporaryDirectory() as directory:
            clock = Clock(); clock.now = 1000.
            first, second = FakeSerialController(), FakeSerialController()
            first.disabled = second.disabled = [True]*4
            with patch("server.time.monotonic", side_effect=clock):
                app = Dashboard(directory, factory=FakeSerialFactory(first, second))
                app.supervisor.clock = clock
                try:
                    app.connect_and_stop()
                    clock.now += 20.
                    self.assertEqual(app.supervisor.output_off_remaining(3), 0.)
                    app.connect_and_stop()
                    self.assertEqual(app.supervisor.output_off_remaining(3), 10.)
                    self.assertGreaterEqual(app.supervisor.compressor_state()["remaining_s"], 300.)
                finally:
                    app.close()

    def test_com_renumber_retains_existing_deadlines_but_needs_fresh_channel_proof(self):
        with tempfile.TemporaryDirectory() as directory:
            clock = Clock(); clock.now = 1000.
            events = []
            devices = {name: FakeKCM(name, events) for name in ("COM3", "COM12")}
            for d in devices.values():d.disabled = [True]*4
            with patch("server.time.monotonic", side_effect=clock):
                app = Dashboard(directory, factory=lambda name, **kwargs: devices[name])
                app.supervisor.clock = clock
                try:
                    with patch("server.usb_ports", return_value=[port("COM3")]):
                        app.connect_and_stop({"port": "AUTO"})
                    clock.now += 20.
                    self.assertEqual(app.supervisor.output_off_remaining(3), 0.)
                    with patch("server.usb_ports", return_value=[port("COM12")]):
                        app.connect_and_stop({"port": "AUTO"})
                    self.assertEqual(app.port, "COM12")
                    self.assertEqual(app.supervisor.output_off_remaining(2), 5.)
                    self.assertEqual(app.supervisor.output_off_remaining(3), 10.)
                    self.assertEqual(app.supervisor.output_off_remaining(4), 5.)
                    self.assertGreaterEqual(app.supervisor.compressor_state()["remaining_s"], 300.)
                finally:
                    app.close()

    def test_new_handle_restart_and_legacy_journal_never_claim_physical_continuity(self):
        for legacy_deadline in (None, -100., 3.):
            with self.subTest(legacy_deadline=legacy_deadline), tempfile.TemporaryDirectory() as directory:
                clock = Clock(); clock.now = 1000.
                wall = 1_800_000_000.
                if legacy_deadline is not None:
                    Path(directory, "cooldowns.json").write_text(json.dumps({
                        "serial:COM3:1": {"humidity": wall+legacy_deadline, "compressor": wall+250.}}))
                device = FakeSerialController(); device.disabled = [True]*4
                device.fixed_readings = [25., 25., 60., 60.]
                with patch("server.time.monotonic", side_effect=clock), patch("server.time.time", return_value=wall):
                    app = Dashboard(directory, factory=FakeSerialFactory(device))
                    app.supervisor.clock = clock
                    try:
                        app.connect_and_stop()
                        app.start(dict(TARGETS, setpoints=[None, None, 50., 50.]))
                        app.poll_once()
                        self.assertTrue(all(device.disabled))
                        self.assertGreaterEqual(app.supervisor.compressor_state()["remaining_s"], 250.)
                        clock.now += 9.999; app.poll_once()
                        self.assertTrue(all(device.disabled))
                        clock.now += .001; app.poll_once()
                        self.assertEqual(device.disabled, [True, True, False, True])
                        app.stop(False)
                        self.assertTrue(all(device.disabled))
                        self.assertTrue(Path(directory, "cooldowns.json").exists())
                    finally:
                        app.close()


if __name__ == "__main__":
    unittest.main()
