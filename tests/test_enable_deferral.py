"""Verified missed enable handling, with fake controller and clock only."""
import copy
import unittest

from test_interlock import Clock, FakeController, InterlockFault, InterlockInterrupted, InterlockSupervisor
from protocol import SafeEnableDeferred, SerialResponseTimeout


class DeferredController(FakeController):
    def __init__(self):
        super().__init__()
        self.defer_channel = None
        self.alter = lambda channels: None
        self.on_defer = lambda: None

    def set_output_disabled(self, channel, disabled):
        if not disabled and channel == self.defer_channel:
            self.writes.append((channel, disabled))
            channels = copy.deepcopy(self.channels)
            self.alter(channels)
            self.on_defer()
            raise SafeEnableDeferred(channel, channels, SerialResponseTimeout("lost echo"))
        return super().set_output_disabled(channel, disabled)


class EnableDeferralTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.stop_requested = False
        self.device = DeferredController()
        self.guard = InterlockSupervisor(lambda: self.stop_requested, clock=self.clock)

    def start(self, engine="software"):
        targets = [25, 25, 50, 50]
        operating = [24, 26, 49, 51] if engine != "legacy" else targets
        self.guard.prepare(self.device, targets, now=0, mode="hold", control_engine=engine,
                           operating_setpoints=operating)
        for channel, sp in zip(self.device.channels, operating):
            channel["sp"] = sp
        self.guard.arm(self.device, now=0)
        self.device.values(20, 20, 30, 30)
        self.device.defer_channel = 2
        self.device.writes.clear()

    def tick(self, stamp):
        self.clock.now = stamp
        return self.guard.tick(self.device, now=stamp)

    def test_defer_then_retry_with_other_pair_continuing(self):
        for engine in ("software", "classic", "legacy"):
            with self.subTest(engine=engine):
                self.setUp()
                self.start(engine)
                self.tick(0)
                pair = self.guard.pairs[0]
                self.assertTrue(self.guard.armed)
                self.assertIsNone(pair.active_channel)
                self.assertFalse(pair.may_be_active)
                self.assertIn("retry deferred", pair.enable_warning)
                self.assertEqual(self.guard.pairs[1].active_channel, 4)
                if pair.control:
                    self.assertIsNone(pair.control.last_transition)
                    saved_control = (pair.control.integral, pair.control.credit)
                for stamp in (1, 2, 4.99):
                    self.tick(stamp)
                self.assertEqual(self.device.writes.count((2, False)), 1)
                if pair.control:
                    self.assertEqual((pair.control.integral, pair.control.credit), saved_control)
                self.device.defer_channel = None
                self.tick(5)
                self.assertEqual(pair.active_channel, 2)
                self.assertEqual(self.device.writes.count((2, False)), 2)
                if pair.control:
                    self.assertEqual(pair.control.last_transition, 5.)

    def test_fresh_opposite_demand_does_not_replay_deferred_direction(self):
        self.start("legacy")
        self.tick(0)
        self.device.values(26, 26, 47, 47)
        self.device.defer_channel = None
        self.tick(5)
        self.assertNotIn((2, False), self.device.writes[1:])
        self.assertNotIn((1, False), self.device.writes)
        self.assertIsNone(self.guard.pairs[0].active_channel)

    def test_repeated_misses_are_spaced_and_do_not_accrue_control_credit(self):
        self.start()
        for stamp in (0, 1, 2, 4, 5, 6, 9, 10):
            self.tick(stamp)
        self.assertEqual(self.device.writes.count((2, False)), 3)
        pair = self.guard.pairs[0]
        self.assertIsNone(pair.active_channel)
        self.assertIsNone(pair.control.last_transition)
        self.assertEqual(pair.enable_deferred_until, 15.)

    def test_deferral_preserves_learned_state_and_freezes_gap_for_both_bases(self):
        for engine in ("software", "classic"):
            for wait in (True, False):
                with self.subTest(engine=engine, wait=wait):
                    self.setUp()
                    self.start(engine)
                    pair = self.guard.pairs[0]
                    pair.control.target = 25.
                    pair.control.integral = -.8
                    pair.control.credit = .4
                    pair.control.response_model.history = [(-2., -1., 1, 1., 0)]
                    self.device.values(20, 19, 30, 30)
                    self.tick(0)
                    self.assertEqual(pair.control.integral, -.8)
                    self.assertEqual(pair.control.credit, .4)
                    self.assertIn((-2., -1., 1, 1., 0), pair.control.response_model.history)
                    self.assertEqual(pair.control.diagnostics["decision"], "enable_deferred")
                    self.assertEqual(pair.control.diagnostics["duty"], 0.)
                    if wait:
                        self.tick(3)
                        self.assertEqual(pair.control.last_pv, 19 if engine == "classic" else 19.5)
                        self.assertEqual((pair.control.integral, pair.control.credit), (-.8, .4))
                    self.device.defer_channel = None
                    self.tick(6)
                    self.assertEqual(pair.active_channel, 2)
                    self.assertEqual((pair.control.integral, pair.control.credit), (-.8, .4))
                    self.assertIn((-2., -1., 1, 1., 0), pair.control.response_model.history)

    def test_humidity_defer_tracks_fresh_environment_without_control_or_power_credit(self):
        for engine in ("software", "classic"):
            with self.subTest(engine=engine):
                self.setUp()
                self.start(engine)
                self.device.defer_channel = 4
                self.device.values(25, 25, 30, 29)
                pair = self.guard.pairs[1]
                pair.control.target = 50.
                pair.control.integral = -.8
                pair.control.credit = .4
                self.tick(0)
                self.assertEqual(pair.enable_deferred_until, 5.)
                for stamp in (1, 2, 3, 4):
                    self.device.values(25 + stamp * .01, 25 + stamp * .03, 30, 29)
                    self.tick(stamp)
                    self.assertEqual((pair.control.integral, pair.control.credit), (-.8, .4))
                    self.assertIsNone(pair.active_channel)
                    self.assertIsNone(pair.control.last_transition)
                    self.assertEqual(pair.control.diagnostics["duty"], 0.)
                model = pair.control.response_model
                self.assertEqual([stamp for stamp, _ in model.environment_samples], list(range(5)))
                for stamp, temperature in model.environment_samples:
                    self.assertAlmostEqual(temperature, 25. + stamp * .02)
                self.assertEqual(len(model._environment_window(4)), 5)
                self.assertTrue(model.history)
                self.assertTrue(all(direction == 0 and power == 0.
                                    for _, _, direction, power, _ in model.history))
                self.assertTrue(all(channel["output_disabled"] for channel in self.device.channels[2:]))
                self.assertEqual(self.device.writes, [(4, False)])

    def test_retarget_during_deferral_uses_new_target_after_delay(self):
        self.start("legacy")
        self.tick(0)
        self.clock.now = 1
        self.guard.suspend_pairs(self.device, {"temperature"}, now=1)
        self.device.channels[0]["sp"] = self.device.channels[1]["sp"] = 19
        self.guard.reconfigure(self.device, [19, 19, 50, 50], {"temperature"}, now=1)
        self.device.defer_channel = None
        self.tick(5)
        self.assertEqual(self.device.writes.count((2, False)), 1)
        self.assertIsNone(self.guard.pairs[0].active_channel)

    def test_stop_while_waiting_prevents_retries(self):
        self.start()
        self.tick(0)
        self.stop_requested = True
        with self.assertRaises(InterlockInterrupted):
            self.tick(5)
        self.assertEqual(self.device.writes.count((2, False)), 1)

    def test_stop_during_deferred_io_is_interrupt(self):
        self.start()
        self.device.on_defer = lambda: setattr(self, "stop_requested", True)
        with self.assertRaises(InterlockInterrupted):
            self.tick(0)
        self.assertFalse(self.guard.armed)
        self.assertTrue(self.guard.pairs[0].may_be_active)
        self.assertEqual(self.device.writes, [(2, False)])

    def test_unsafe_or_malformed_deferred_snapshots_fault(self):
        def invalid_id(channels):
            channels[1]["id"] = 99
        def bad_sensor(channels):
            channels[1]["pv"] = None
        def other_enabled(channels):
            channels[2]["output_disabled"] = False
        def wrong_profile(channels):
            channels[1]["sp"] += 1
        for alter in (invalid_id, bad_sensor, other_enabled, wrong_profile):
            with self.subTest(alter=alter.__name__):
                self.setUp()
                self.start()
                self.device.alter = alter
                with self.assertRaises(InterlockFault):
                    self.tick(0)
                self.assertFalse(self.guard.armed)
                self.assertTrue(self.guard.pairs[0].may_be_active)
                self.assertEqual(self.device.writes, [(2, False)])

    def test_disable_failure_still_faults(self):
        self.start("legacy")
        self.device.defer_channel = None
        self.tick(0)
        self.device.fail = (2, True)
        self.device.values(25, 25, 47, 47)
        with self.assertRaises(InterlockFault):
            self.tick(1)
        self.assertFalse(self.guard.armed)


if __name__ == "__main__":
    unittest.main()
