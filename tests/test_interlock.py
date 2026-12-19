import copy
import math
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from interlock import InterlockSupervisor as PhysicalInterlockSupervisor, InterlockFault, InterlockInterrupted


def InterlockSupervisor(*args, **kwargs):
    """These established scenarios start with a known, long-disabled fixture.

    Fresh/unknown physical startup and actuator floors have separate tests.
    """
    guard = PhysicalInterlockSupervisor(*args, **kwargs)
    guard.restore_output_off_ages(dict.fromkeys(range(1, 5), 3600.))
    return guard


class Clock:
    def __init__(self):
        self.now = 0.

    def __call__(self):
        return self.now


class FakeController:
    """Every successful write asserts mutual exclusion, including transient states."""
    def __init__(self):
        self.channels = [dict(id=i+1, pv=25. if i < 2 else 50., sp=25. if i < 2 else 50.,
                              output_disabled=True, sensor_error=None, output=0) for i in range(4)]
        self.writes = []
        self.history = []
        self.fail = None
        self.ignore = None
        self.after_write = lambda *_: None
        self.after_read = lambda: None

    def read_snapshot(self):
        if self.fail == "read":
            raise IOError("injected serial failure")
        result = copy.deepcopy(self.channels)
        self.after_read()
        return result

    def set_output_disabled(self, channel, disabled):
        self.writes.append((channel, disabled))
        if self.fail == (channel, disabled):
            raise IOError("injected write failure")
        if self.ignore != (channel, disabled):
            self.channels[channel-1]["output_disabled"] = disabled
        state = tuple(c["output_disabled"] for c in self.channels)
        assert state[0] or state[1], "temperature outputs overlapped"
        assert state[2] or state[3], "humidity outputs overlapped"
        self.history.append(state)
        self.after_write(channel, disabled)

    def values(self, a, b, c, d):
        for channel, value in zip(self.channels, (a, b, c, d)):
            channel["pv"] = value


class InterlockTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.stop_requested = False
        self.control = FakeController()
        # Keep the original long-interval regression scenarios explicit. New
        # mode/edit tests below exercise the current five-second default.
        self.guard = InterlockSupervisor(lambda: self.stop_requested, deadtime_s=180., clock=self.clock)

    def at(self, when, method, *args, **kwargs):
        self.clock.now = float(when)
        return method(*args, now=float(when), **kwargs)

    def arm(self, targets=None):
        self.at(0, self.guard.prepare, self.control, [25, 25, 50, 50] if targets is None else targets, mode="hold")
        self.at(0, self.guard.arm, self.control)

    def enabled(self):
        return [c["id"] for c in self.control.channels if not c["output_disabled"]]

    def test_prepare_disables_four_and_first_arm_is_ready_without_delay(self):
        self.control.channels[0]["output_disabled"] = False
        self.control.channels[2]["output_disabled"] = False
        self.arm()
        self.assertEqual(self.control.writes, [(1, True), (2, True), (3, True), (4, True)])
        self.assertEqual(self.guard.snapshot(0)["temperature"]["phase"], "idle")
        self.assertEqual(self.guard.cooldowns(0), dict(temperature=0., humidity=0.))
        self.control.values(24, 24.1, 53, 54)
        self.at(0, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [2, 3])
        self.assertEqual(self.guard.snapshot(0)["temperature"]["phase"], "heating")
        self.assertEqual(self.guard.snapshot(0)["humidity"]["phase"], "drying")

    def test_neutral_band_and_disagreeing_directions_never_start(self):
        self.arm()
        self.control.values(25, 25, 50, 50)
        self.at(180, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [])
        self.assertEqual(self.guard.snapshot(180)["temperature"]["phase"], "idle")
        self.control.values(24.7, 25.4, 47.5, 52.5)
        self.at(181, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [])

    def test_pair_mean_must_pass_start_threshold(self):
        self.arm()
        self.control.values(24.6, 24.8, 47, 49)
        self.at(180, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [])
        self.control.values(24.6, 24.5, 47, 47.5)
        self.at(181, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [2, 4])
        self.assertEqual(self.guard.snapshot(181)["temperature"]["phase"], "heating")
        self.assertEqual(self.guard.snapshot(181)["humidity"]["phase"], "humidifying")

    def test_large_sensor_difference_warns_but_mean_selects_direction(self):
        cases = (
            ((26, 22, 60, 34), [2, 4], (24., 47.)),
            ((24, 28, 40, 68), [3], (26., 54.)),
        )
        for values, enabled, means in cases:
            with self.subTest(values=values):
                self.control = FakeController()
                self.guard = InterlockSupervisor(lambda: self.stop_requested, clock=self.clock)
                self.arm()
                self.control.values(*values)
                self.at(0, self.guard.tick, self.control)
                self.assertEqual(self.enabled(), enabled)
                state = self.guard.snapshot(0)
                for name, mean in zip(("temperature", "humidity"), means):
                    self.assertEqual(state[name]["mean_pv"], mean)
                    self.assertTrue(state[name]["difference_warning"])
                self.assertEqual(state["temperature"]["sensor_difference"], 4.)
                self.assertEqual(state["humidity"]["sensor_difference"], abs(values[2] - values[3]))
                self.assertTrue(self.guard.armed)
                self.assertIsNone(self.guard.fault)

    def test_mean_controls_stop_threshold_and_retains_reversal_interval(self):
        self.arm()
        self.control.values(26, 22, 60, 34)  # Means 24 C and 47 RH; one PV is already above target.
        self.at(0, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [2, 4])
        self.control.values(30, 18, 70, 24)  # Same means: individual high PV must not stop the pair.
        self.at(1, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [2, 4])
        self.control.values(30, 19.8, 70, 29)  # Means reach the unchanged 24.9 / 49.5 stop thresholds.
        self.at(2, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [])
        self.assertEqual(self.guard.cooldowns(2), dict(temperature=180., humidity=180.))
        self.control.values(24, 28, 40, 68)
        self.at(181.999, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [])
        self.at(182, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [3])

    def test_warning_thresholds_and_unselected_group_are_informational(self):
        self.arm([25, 25, None, None])
        self.control.values(24.25, 25.75, 46, 54)
        self.at(0, self.guard.tick, self.control)
        state = self.guard.snapshot(0)
        self.assertFalse(state["temperature"]["difference_warning"])
        self.assertFalse(state["humidity"]["difference_warning"])
        self.assertEqual(state["temperature"]["thresholds"]["sensor_difference_warning"], 1.5)
        self.assertEqual(state["humidity"]["thresholds"]["sensor_difference_warning"], 8.)
        self.control.values(24, 26, 10, 90)
        self.at(1, self.guard.tick, self.control)
        state = self.guard.snapshot(1)
        self.assertTrue(state["temperature"]["difference_warning"])
        self.assertTrue(state["humidity"]["difference_warning"])
        self.assertEqual(state["humidity"]["phase"], "disabled")
        self.assertEqual(state["humidity"]["mean_pv"], 50.)
        self.assertEqual(self.enabled(), [])
        self.assertTrue(self.guard.armed)

    def test_invalid_pair_reading_clears_metrics_without_single_sensor_fallback(self):
        for invalid in (dict(pv=None), dict(pv=float("nan")), dict(pv=float("inf")),
                        dict(pv=True), dict(pv=26, sensor_error="HH")):
            with self.subTest(invalid=invalid):
                self.control = FakeController()
                self.guard = InterlockSupervisor(lambda: self.stop_requested, clock=self.clock)
                self.arm()
                self.control.values(26, 22, 50, 50)
                self.guard.observe_outputs(self.control.read_snapshot())
                self.assertTrue(self.guard.snapshot(0)["temperature"]["difference_warning"])
                self.control.channels[0].update(invalid)
                self.guard.observe_outputs(self.control.read_snapshot())
                state = self.guard.snapshot(0)["temperature"]
                self.assertIsNone(state["mean_pv"])
                self.assertIsNone(state["sensor_difference"])
                self.assertFalse(state["difference_warning"])
                before = list(self.control.writes)
                with self.assertRaises(InterlockFault):
                    self.at(0, self.guard.tick, self.control)
                self.assertEqual(self.control.writes, before)
                self.assertEqual(self.enabled(), [])

    def test_mean_of_large_finite_readings_does_not_overflow(self):
        self.control.values(1.7e308, 1.7e308, -1.7e308, -1.7e308)
        self.guard.observe_outputs(self.control.read_snapshot())
        state = self.guard.snapshot(0)
        self.assertEqual(state["temperature"]["mean_pv"], 1.7e308)
        self.assertEqual(state["humidity"]["mean_pv"], -1.7e308)
        self.assertEqual(state["temperature"]["sensor_difference"], 0.)
        self.assertFalse(state["temperature"]["difference_warning"])

    def test_heating_restart_and_drying_to_humidifying_buffer(self):
        self.arm()
        self.control.values(24, 24.1, 53, 54)
        self.at(180, self.guard.tick, self.control)
        self.control.values(25, 25.2, 50, 51)
        self.at(181, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [])
        self.assertEqual(self.control.writes[-4:], [(2, True), (1, True), (3, True), (4, True)])
        self.control.values(24, 24.1, 47, 47.5)
        self.at(360.999, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [])
        self.at(361, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [2, 4])

    def test_heating_to_passive_cooling_and_humidifying_to_drying_buffer(self):
        self.arm()
        self.control.values(24, 24.1, 47, 47.5)
        self.at(180, self.guard.tick, self.control)
        self.control.values(24.8, 25, 49, 50)
        self.at(181, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [])
        self.control.values(26, 26.1, 53, 54)
        self.at(360.999, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [])
        self.at(361, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [3])

    def test_same_direction_restart_also_waits_180_seconds(self):
        self.arm()
        self.control.values(24, 24, 50, 50)
        self.at(180, self.guard.tick, self.control)
        self.control.values(24.9, 24.9, 50, 50)
        self.at(181, self.guard.tick, self.control)
        self.control.values(24, 24, 50, 50)
        self.at(360, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [])
        self.at(361, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [2])

    def test_external_disable_starts_new_buffer(self):
        self.arm()
        self.control.values(24, 24, 50, 50)
        self.at(180, self.guard.tick, self.control)
        self.control.channels[1]["output_disabled"] = True
        self.at(181, self.guard.tick, self.control)
        self.at(360, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [])
        self.at(361, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [2])

    def test_slow_disable_io_cannot_shorten_buffer(self):
        self.arm()
        self.control.values(24, 24, 50, 50)
        self.at(180, self.guard.tick, self.control)
        self.control.values(25, 25, 50, 50)
        self.control.after_write = lambda *_: setattr(self.clock, "now", self.clock.now + 2)
        self.at(181, self.guard.tick, self.control)
        self.assertEqual(self.guard.snapshot(185)["temperature"]["remaining_s"], 180)
        self.control.after_write = lambda *_: None
        self.control.values(24, 24, 50, 50)
        self.at(364.999, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [])
        self.at(365, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [2])

    def test_invalid_or_unbound_targets_do_not_write(self):
        for values in ([25, 26, 50, 50], [25, 25, 50, 51], [25, 25, 101, 101], [float("nan"), 25, 50, 50],
                       [None, None, None, None], [25, None, 50, 50], [25, 25, None, 50],
                       [None, None, True, True], [None, None, float("inf"), float("inf")]):
            with self.assertRaises(ValueError):
                self.at(0, self.guard.prepare, self.control, values)
        self.assertEqual(self.control.writes, [])

    def test_temperature_only_leaves_humidity_disabled_and_sp_unchanged(self):
        self.control.channels[2].update(sp=40, output_disabled=False)
        self.control.channels[3]["sp"] = 20
        self.arm([25, 25, None, None])
        self.assertEqual(self.control.writes, [(1, True), (2, True), (3, True), (4, True)])
        state = self.guard.snapshot(0)["humidity"]
        self.assertEqual(state["phase"], "disabled")
        self.assertIsNone(state["target"])
        self.assertIsNone(state["active_channel"])
        self.assertEqual(state["remaining_s"], 0)
        self.control.values(24, 24.1, 53, 54)
        self.at(0, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [2])
        self.at(10000, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [2])
        self.assertEqual([c["sp"] for c in self.control.channels[2:]], [40, 20])
        self.assertEqual(self.guard.snapshot(10000)["humidity"]["phase"], "disabled")
        self.assertFalse(any(channel in (3, 4) and not disabled for channel, disabled in self.control.writes))

    def test_humidity_only_leaves_temperature_disabled_and_sp_unchanged(self):
        self.control.channels[0].update(sp=40, output_disabled=False)
        self.control.channels[1]["sp"] = 15
        self.arm([None, None, 50, 50])
        self.assertEqual(self.control.writes, [(1, True), (2, True), (3, True), (4, True)])
        self.control.values(26, 26.1, 47, 47.5)
        self.at(0, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [4])
        self.assertEqual([c["sp"] for c in self.control.channels[:2]], [40, 15])
        state = self.guard.snapshot(180)["temperature"]
        self.assertEqual(state["phase"], "disabled")
        self.assertIsNone(state["target"])
        self.assertEqual(state["remaining_s"], 0)
        self.assertFalse(any(channel in (1, 2) and not disabled for channel, disabled in self.control.writes))

    def test_unselected_external_enable_faults_before_any_transition(self):
        for targets, unexpected in (([25, 25, None, None], 3), ([25, 25, None, None], 4),
                                    ([None, None, 50, 50], 1), ([None, None, 50, 50], 2)):
            with self.subTest(targets=targets, channel=unexpected):
                self.guard.reset()
                self.control = FakeController()
                self.arm(targets)
                self.control.values(26, 26, 53, 53)
                self.control.channels[unexpected - 1]["output_disabled"] = False
                before = list(self.control.writes)
                with self.assertRaisesRegex(InterlockFault, "unselected"):
                    self.at(180, self.guard.tick, self.control)
                self.assertEqual(before, self.control.writes)
                self.assertFalse(self.guard.armed)

    def test_unselected_sensor_health_still_faults_without_writes(self):
        for targets, mutation in (
            ([25, 25, None, None], lambda c: c[2].update(sensor_error="HH", pv=None)),
            ([25, 25, None, None], lambda c: c[2].update(pv=float("inf"))),
            ([None, None, 50, 50], lambda c: c[0].update(pv=float("nan"))),
            ([None, None, 50, 50], lambda c: c[0].update(pv=True)),
        ):
            with self.subTest(targets=targets):
                self.guard.reset()
                self.control = FakeController()
                self.arm(targets)
                mutation(self.control.channels)
                before = list(self.control.writes)
                with self.assertRaises(InterlockFault):
                    self.at(180, self.guard.tick, self.control)
                self.assertEqual(before, self.control.writes)
                self.assertFalse(self.guard.armed)

    def test_selected_group_sp_is_still_verified(self):
        for targets, altered in (([25, 25, None, None], 0), ([None, None, 50, 50], 2)):
            with self.subTest(targets=targets):
                self.guard.reset()
                self.control = FakeController()
                self.at(0, self.guard.prepare, self.control, targets)
                self.control.channels[altered]["sp"] += 1
                with self.assertRaisesRegex(InterlockFault, "setpoint"):
                    self.at(0, self.guard.arm, self.control)
                self.assertEqual(self.enabled(), [])

    def test_new_selection_starts_unused_group_without_losing_previous_cooldown(self):
        self.arm([25, 25, None, None])
        self.control.values(24, 24, 53, 53)
        self.at(180, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [2])
        self.at(181, self.guard.prepare, self.control, [None, None, 50, 50])
        self.at(181, self.guard.arm, self.control)
        self.assertEqual(self.enabled(), [])
        self.assertEqual(self.guard.snapshot(181)["temperature"]["phase"], "disabled")
        self.assertEqual(self.guard.cooldowns(181), dict(temperature=180., humidity=0.))
        self.at(181, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [3])

    def test_external_enable_of_unselected_group_during_selected_enable_faults(self):
        self.arm([25, 25, None, None])
        self.control.values(24, 24, 53, 53)
        def unexpected_enable(channel, disabled):
            if channel == 2 and not disabled:
                self.control.channels[2]["output_disabled"] = False
        self.control.after_write = unexpected_enable
        with self.assertRaisesRegex(InterlockFault, "unselected"):
            self.at(180, self.guard.tick, self.control)
        self.assertNotIn((3, False), self.control.writes)
        self.assertFalse(self.guard.armed)

    def test_arm_requires_disabled_outputs_and_exact_sp(self):
        self.at(0, self.guard.prepare, self.control, {"temperature": 25, "humidity": 50})
        self.control.channels[0]["sp"] = 26
        with self.assertRaises(InterlockFault):
            self.at(0, self.guard.arm, self.control)
        with self.assertRaises(InterlockFault):
            self.at(180, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [])

    def test_output_percentage_is_not_physical_contact_feedback(self):
        for c in self.control.channels:
            c["output"] = 100
        self.arm()
        self.assertTrue(self.guard.armed)
        self.assertEqual(self.enabled(), [])

    def test_failed_disable_latches_and_prohibits_enable(self):
        self.arm()
        self.control.values(24, 24, 50, 50)
        self.at(180, self.guard.tick, self.control)
        self.control.values(25, 25, 50, 50)
        self.control.fail = (1, True)
        with self.assertRaises(InterlockFault):
            self.at(181, self.guard.tick, self.control)
        before = list(self.control.writes)
        self.control.fail = None
        with self.assertRaises(InterlockFault):
            self.at(400, self.guard.tick, self.control)
        self.assertEqual(before, self.control.writes)
        self.assertTrue(self.guard.fault)

    def test_failed_disable_readback_prevents_arming(self):
        self.control.channels[0]["output_disabled"] = False
        self.control.ignore = (1, True)
        with self.assertRaises(InterlockFault):
            self.at(0, self.guard.prepare, self.control, [25, 25, 50, 50])
        self.assertFalse(self.guard.prepared)
        self.assertTrue(all(disabled for _, disabled in self.control.writes))

    def test_dual_enabled_or_unexpected_single_enable_faults_before_writes(self):
        for altered in ((0, 1), (0,)):
            self.guard.reset()
            self.control = FakeController()
            self.arm()
            for index in altered:
                self.control.channels[index]["output_disabled"] = False
            before = list(self.control.writes)
            with self.assertRaises(InterlockFault):
                self.at(180, self.guard.tick, self.control)
            self.assertEqual(before, self.control.writes)

    def test_sensor_fault_or_sp_drift_latches(self):
        mutations = [
            lambda c: c[0].update(sensor_error="HH", pv=None),
            lambda c: c[0].update(pv=float("nan")),
            lambda c: c[1].update(sp=24),
        ]
        for mutation in mutations:
            self.guard.reset()
            self.control = FakeController()
            self.arm()
            mutation(self.control.channels)
            before = list(self.control.writes)
            with self.assertRaises(InterlockFault):
                self.at(180, self.guard.tick, self.control)
            self.assertEqual(before, self.control.writes)
            self.assertFalse(self.guard.armed)

    def test_serial_read_failure_latches_without_enable(self):
        self.arm()
        self.control.fail = "read"
        before = list(self.control.writes)
        with self.assertRaises(InterlockFault):
            self.at(180, self.guard.tick, self.control)
        self.assertEqual(before, self.control.writes)

    def test_stop_callback_before_and_between_calls(self):
        self.stop_requested = True
        with self.assertRaises(InterlockInterrupted):
            self.at(0, self.guard.prepare, self.control, [25, 25, 50, 50])
        self.assertEqual(self.control.writes, [])
        self.stop_requested = False
        self.arm()
        self.control.values(26, 26, 53, 53)
        self.control.after_read = lambda: setattr(self, "stop_requested", True)
        before = list(self.control.writes)
        with self.assertRaises(InterlockInterrupted):
            self.at(180, self.guard.tick, self.control)
        self.assertEqual(before, self.control.writes)

    def test_stop_during_enable_never_enables_next_pair(self):
        self.arm()
        self.control.values(24, 24, 53, 53)
        self.control.after_write = lambda *_: setattr(self, "stop_requested", True)
        with self.assertRaises(InterlockInterrupted):
            self.at(180, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [2])  # Caller must now stop all channels.
        self.assertNotIn((3, False), self.control.writes)
        self.assertFalse(self.guard.armed)

    def test_failed_enable_readback_survives_reset_and_preserves_restart_cooldown(self):
        self.arm([25, 25, None, None])
        self.control.values(24, 24, 50, 50)
        failure = RuntimeError("Readback timed out after the enable command was accepted")
        def failed_readback(channel, disabled):
            if channel == 2 and not disabled:
                raise failure
        self.control.after_write = failed_readback
        with self.assertRaises(InterlockFault) as caught:
            self.at(0, self.guard.tick, self.control)
        self.assertIs(caught.exception.__cause__, failure)
        self.assertIn(str(failure), str(caught.exception))
        self.assertEqual(self.enabled(), [2])
        self.assertIsNone(self.guard.pairs[0].active_channel)
        self.assertTrue(self.guard.pairs[0].may_be_active)
        self.stop_requested = True
        self.guard.reset()
        self.control.after_write = lambda *_: None
        for channel in range(1, 5):
            self.control.set_output_disabled(channel, True)
        self.at(5, self.guard.quiesce, self.control.read_snapshot())
        self.assertEqual(self.guard.cooldowns(5), dict(temperature=180., humidity=0.))
        self.stop_requested = False
        self.guard.reset()
        self.at(35, self.guard.prepare, self.control, [25, 25, None, None])
        self.at(35, self.guard.arm, self.control)
        self.assertEqual(self.guard.cooldowns(35)["temperature"], 150.)
        self.at(184.999, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [])
        self.at(185, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [2])

    def test_verified_enable_snapshot_avoids_immediate_duplicate_read(self):
        self.arm([25, 25, None, None])
        self.control.values(24, 24, 50, 50)
        original_read = self.control.read_snapshot
        original_write = self.control.set_output_disabled
        reads = []
        def read():
            reads.append("read_snapshot")
            return original_read()
        def write_with_verified_snapshot(channel, disabled):
            original_write(channel, disabled)
            return self.control.read_snapshot()
        self.control.read_snapshot = read
        self.control.set_output_disabled = write_with_verified_snapshot
        channels = self.at(0, self.guard.tick, self.control)
        # One pre-decision read and one verified read inside the controller's
        # write transaction; no third FE read follows the successful enable.
        self.assertEqual(len(reads), 2)
        self.assertEqual(self.enabled(), [2])
        self.assertFalse(channels[1]["output_disabled"])
        self.assertTrue(channels[0]["output_disabled"])

    def test_device_round_trip_and_restore_cannot_shorten_existing_cooldown(self):
        first, second = ("serial", "COM3", 1), ("serial", "COM4", 1)
        self.guard.bind_device(first)
        self.guard.restore_output_off_ages(dict.fromkeys(range(1, 5), 3600.))
        self.arm([25, 25, None, None])
        self.control.values(24, 24, 50, 50)
        self.at(0, self.guard.tick, self.control)
        self.guard.reset()
        for channel in range(1, 5):
            self.control.set_output_disabled(channel, True)
        self.at(10, self.guard.quiesce, self.control.read_snapshot())
        self.guard.bind_device(second)
        self.assertEqual(self.guard.cooldowns(20), dict(temperature=0., humidity=0.))
        self.guard.restore_cooldowns(dict(temperature=30., humidity=60.), now=20)
        self.guard.bind_device(first)
        self.assertEqual(self.guard.cooldowns(20), dict(temperature=170., humidity=0.))
        self.guard.restore_cooldowns(dict(temperature=5., humidity=0.), now=20)
        self.assertEqual(self.guard.cooldowns(20)["temperature"], 170.)
        self.guard.restore_cooldowns(dict(temperature=180., humidity=0.), now=20)
        self.assertEqual(self.guard.cooldowns(20)["temperature"], 180.)
        self.guard.reset()
        self.assertEqual(self.guard.cooldowns(20)["temperature"], 180.)
        self.guard.bind_device(second)
        self.assertEqual(self.guard.cooldowns(20), dict(temperature=30., humidity=60.))

    def test_clock_rollback_and_short_deadtime_rejected(self):
        self.arm()
        self.at(180, self.guard.tick, self.control)
        with self.assertRaises(InterlockFault):
            self.at(179, self.guard.tick, self.control)
        with self.assertRaises(ValueError):
            InterlockSupervisor(deadtime_s=.999)


class SingleAndLiveTargetTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.stop_requested = False
        self.control = FakeController()
        self.guard = InterlockSupervisor(lambda: self.stop_requested, clock=self.clock)

    def at(self, when, method, *args, **kwargs):
        self.clock.now = float(when)
        return method(*args, now=float(when), **kwargs)

    def start(self, values=(24, 24, 47, 47), targets=(25, 25, 50, 50), mode="single"):
        self.control.values(*values)
        self.at(0, self.guard.prepare, self.control, targets, mode=mode)
        self.at(0, self.guard.arm, self.control)

    def enabled(self):
        return [c["id"] for c in self.control.channels if not c["output_disabled"]]

    def write_sp(self, targets):
        for channel, target in zip(self.control.channels, targets):
            if target is not None:
                self.assertTrue(channel["output_disabled"], "SP changed while output was enabled")
                channel["sp"] = target

    def test_default_single_already_in_tolerance_reaches_without_enable(self):
        self.control.values(25, 25.1, 50, 50.5)
        self.at(0, self.guard.prepare, self.control, [25, 25, 50, 50])
        self.at(0, self.guard.arm, self.control)
        state = self.guard.snapshot(0)
        self.assertEqual(state["control_mode"], "single")
        self.assertEqual(state["deadtime_s"], 5.)
        self.assertTrue(state["completed"])
        self.assertEqual(state["temperature"]["phase"], "reached")
        self.assertTrue(state["humidity"]["reached"])
        self.control.values(20, 20, 30, 30)
        before = list(self.control.writes)
        self.at(100, self.guard.tick, self.control)
        self.assertEqual(self.control.writes, before)
        self.assertEqual(self.enabled(), [])
        self.assertTrue(self.guard.snapshot(100)["completed"])

    def test_single_starts_inside_hold_start_band_and_stops_only_at_measured_tolerance(self):
        self.start(values=(24.8, 24.8, 49, 49))
        self.at(0, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [2, 4])
        self.control.values(24.89, 24.89, 49.49, 49.49)
        self.at(1, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [2, 4])
        self.assertFalse(self.guard.snapshot(1)["completed"])
        self.control.values(24.9, 24.9, 49.5, 49.5)
        self.at(2, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [])
        state = self.guard.snapshot(2)
        self.assertTrue(state["completed"])
        self.assertTrue(state["temperature"]["reached"])
        self.assertEqual(self.guard.cooldowns(2), dict(temperature=5., humidity=5.))
        self.control.values(26, 26, 55, 55)
        before = list(self.control.writes)
        self.at(10, self.guard.tick, self.control)
        self.assertEqual(self.control.writes, before)
        self.assertEqual(self.guard.snapshot(10)["humidity"]["phase"], "reached")

    def test_single_crossing_target_latches_each_pair_independently(self):
        self.start(values=(24, 24, 53, 53))
        self.at(0, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [2, 3])
        self.control.values(26, 26, 52, 52)
        self.at(1, self.guard.tick, self.control)
        state = self.guard.snapshot(1)
        self.assertTrue(state["temperature"]["reached"])
        self.assertFalse(state["humidity"]["reached"])
        self.assertFalse(state["completed"])
        self.assertEqual(self.enabled(), [3])
        self.control.values(28, 28, 48, 48)
        self.at(2, self.guard.tick, self.control)
        self.assertTrue(self.guard.snapshot(2)["completed"])
        self.assertEqual(self.enabled(), [])

    def test_hold_repeats_corrections_after_five_second_interval(self):
        self.start(mode="hold")
        initial = self.guard.snapshot(0)
        self.assertEqual(initial["temperature"]["phase"], "ready")
        self.assertEqual(initial["humidity"]["phase"], "ready")
        self.assertEqual(initial["temperature"]["remaining_s"], 0.)
        self.assertEqual(self.enabled(), [], "ready is not an unconfirmed output enable")
        self.at(0, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [2, 4])
        self.control.values(25, 25, 50, 50)
        self.at(1, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [])
        self.assertEqual(self.guard.snapshot(1)["temperature"]["phase"], "buffer")
        self.control.values(26, 26, 53, 53)
        self.at(5.999, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [])
        self.at(6, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [3])
        state = self.guard.snapshot(6)
        self.assertFalse(state["completed"])
        self.assertFalse(state["temperature"]["reached"])
        self.assertEqual(state["temperature"]["thresholds"]["start_band"], .3)
        self.assertEqual(state["humidity"]["thresholds"]["start_band"], 2.)

    def test_hold_initial_neutral_band_remains_idle(self):
        self.start(values=(24.8, 24.8, 49, 49), mode="hold")
        initial = self.guard.snapshot(0)
        self.assertEqual(initial["temperature"]["phase"], "idle")
        self.assertEqual(initial["humidity"]["phase"], "idle")
        self.assertFalse(initial["temperature"]["reached"])
        self.at(0, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [])
        self.assertEqual(self.guard.snapshot(0)["temperature"]["phase"], "idle")
        self.assertFalse(self.guard.snapshot(0)["completed"])

    def test_live_edit_active_subset_preserves_other_output_and_remaining_timer(self):
        self.start(mode="hold")
        self.at(0, self.guard.tick, self.control)
        before = len(self.control.writes)
        self.at(1, self.guard.suspend_pairs, self.control, {"temperature"})
        self.assertEqual(self.control.writes[before:], [(2, True), (1, True)])
        self.assertEqual(self.enabled(), [4])
        humidity = copy.deepcopy(self.guard.snapshot(1)["humidity"])
        self.control.channels[0]["sp"] = self.control.channels[1]["sp"] = 27.
        self.at(4, self.guard.reconfigure, self.control, [27, 27, 50, 50], {"temperature"})
        state = self.guard.snapshot(4)
        self.assertEqual(state["humidity"], humidity)
        self.assertEqual(state["temperature"]["remaining_s"], 2.)
        self.at(5.999, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [4])
        self.at(6, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [2, 4])

    def test_single_live_target_edit_rearms_only_changed_reached_pair(self):
        self.start(values=(25, 25, 50, 50))
        self.assertTrue(self.guard.snapshot(0)["completed"])
        self.at(1, self.guard.suspend_pairs, self.control, {"temperature"})
        self.write_sp([27, 27, None, None])
        self.at(1, self.guard.reconfigure, self.control, [27, 27, 50, 50], {"temperature"})
        state = self.guard.snapshot(1)
        self.assertFalse(state["temperature"]["reached"])
        self.assertTrue(state["humidity"]["reached"])
        self.assertFalse(state["completed"])
        self.assertEqual(state["temperature"]["remaining_s"], 0.)
        self.control.values(25, 25, 40, 40)
        self.at(1, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [2])
        self.control.values(27, 27, 40, 40)
        self.at(2, self.guard.tick, self.control)
        self.assertTrue(self.guard.snapshot(2)["completed"])
        self.at(3, self.guard.suspend_pairs, self.control, {"temperature"})
        self.write_sp([29, 29, None, None])
        self.at(3, self.guard.reconfigure, self.control, [29, 29, 50, 50], {"temperature"})
        self.assertEqual(self.guard.cooldowns(3)["temperature"], 4.)
        self.at(6.999, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [])
        self.at(7, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [2])

    def test_live_all_blank_monitors_then_can_enable_a_group(self):
        self.start()
        self.at(0, self.guard.tick, self.control)
        self.at(1, self.guard.suspend_pairs, self.control, {"temperature", "humidity"})
        self.at(1, self.guard.reconfigure, self.control, [None] * 4, {"temperature", "humidity"})
        before = list(self.control.writes)
        self.at(10, self.guard.tick, self.control)
        state = self.guard.snapshot(10)
        self.assertTrue(state["armed"])
        self.assertFalse(state["completed"])
        self.assertEqual(state["temperature"]["phase"], "disabled")
        self.assertEqual(state["humidity"]["phase"], "disabled")
        self.assertEqual(self.control.writes, before)
        self.at(11, self.guard.suspend_pairs, self.control, {"humidity"})
        self.write_sp([None, None, 50, 50])
        self.at(11, self.guard.reconfigure, self.control, [None, None, 50, 50], {"humidity"})
        self.at(11, self.guard.tick, self.control)
        self.assertEqual(self.enabled(), [4])

    def test_live_reconfigure_requires_confirmed_suspension_and_verified_new_sp(self):
        self.start()
        with self.assertRaisesRegex(InterlockFault, "Suspend"):
            self.at(0, self.guard.reconfigure, self.control, [26, 26, 50, 50], {"temperature"})
        self.assertFalse(self.guard.armed)
        self.guard.reset()
        self.start()
        self.at(1, self.guard.suspend_pairs, self.control, {"temperature"})
        self.control.channels[0]["sp"] = 26  # The second write was not verified.
        before = list(self.control.writes)
        with self.assertRaisesRegex(InterlockFault, "setpoint"):
            self.at(1, self.guard.reconfigure, self.control, [26, 26, 50, 50], {"temperature"})
        self.assertEqual(self.control.writes, before)
        self.assertFalse(self.guard.armed)

    def test_failed_suspend_cannot_reenable(self):
        self.start()
        self.at(0, self.guard.tick, self.control)
        self.control.fail = (2, True)
        with self.assertRaises(InterlockFault):
            self.at(1, self.guard.suspend_pairs, self.control, {"temperature"})
        before = list(self.control.writes)
        with self.assertRaises(InterlockFault):
            self.at(7, self.guard.tick, self.control)
        self.assertEqual(self.control.writes, before)
        self.assertTrue(self.guard.pairs[0].may_be_active)

    def test_stop_during_suspension_prevents_more_writes_or_reconfiguration(self):
        self.start()
        self.at(0, self.guard.tick, self.control)
        before = len(self.control.writes)
        self.control.after_write = lambda *_: setattr(self, "stop_requested", True)
        with self.assertRaises(InterlockInterrupted):
            self.at(1, self.guard.suspend_pairs, self.control, {"temperature", "humidity"})
        self.assertEqual(self.control.writes[before:], [(2, True)])
        with self.assertRaises(InterlockInterrupted):
            self.at(1, self.guard.reconfigure, self.control, [26, 26, 55, 55], {"temperature", "humidity"})
        self.assertEqual(self.control.writes[before:], [(2, True)])
        self.assertFalse(self.guard.armed)

    def test_completed_or_monitor_only_run_still_checks_all_sensor_health(self):
        for monitor_only in (False, True):
            with self.subTest(monitor_only=monitor_only):
                self.setUp()
                self.start(values=(25, 25, 50, 50))
                if monitor_only:
                    self.at(1, self.guard.suspend_pairs, self.control, {"temperature", "humidity"})
                    self.at(1, self.guard.reconfigure, self.control, [None] * 4, {"temperature", "humidity"})
                self.control.channels[3].update(pv=None, sensor_error="HH")
                before = list(self.control.writes)
                with self.assertRaisesRegex(InterlockFault, "invalid sensor"):
                    self.at(2, self.guard.tick, self.control)
                self.assertEqual(self.control.writes, before)
                self.assertFalse(self.guard.armed)

    def test_short_interval_restore_is_clamped_and_never_shortened(self):
        self.assertEqual(self.guard.deadtime_s, 5.)
        self.guard.restore_cooldowns(dict(temperature=180., humidity=3.), now=0)
        self.assertEqual(self.guard.cooldowns(0), dict(temperature=5., humidity=3.))
        self.guard.restore_cooldowns(dict(temperature=.5), now=1)
        self.assertEqual(self.guard.cooldowns(1)["temperature"], 4.)
        self.assertEqual(InterlockSupervisor(deadtime_s=1).deadtime_s, 1.)
        for invalid in (0, .5, True, float("inf"), float("nan")):
            with self.assertRaises(ValueError):
                InterlockSupervisor(deadtime_s=invalid)

    def test_invalid_mode_and_empty_initial_run_never_write(self):
        with self.assertRaises(ValueError):
            self.at(0, self.guard.prepare, self.control, [25, 25, 50, 50], mode="unexpected")
        with self.assertRaises(ValueError):
            self.at(0, self.guard.prepare, self.control, [None] * 4)
        self.assertEqual(self.control.writes, [])


class SoftwareEngineTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.control = FakeController()
        self.guard = InterlockSupervisor(clock=self.clock)

    def ready(self, mode="hold", targets=None, operating=None):
        targets = targets or [70, 70, None, None]
        operating = operating or [69, 71, None, None]
        self.guard.prepare(self.control, targets, now=0, mode=mode,
                           control_engine="software", operating_setpoints=operating)
        for c, sp in zip(self.control.channels, operating):
            if sp is not None:
                c["sp"] = sp
        self.guard.arm(self.control, now=0)

    def tick(self, now):
        self.clock.now = now
        return self.guard.tick(self.control, now=now)

    def test_software_requires_explicit_operating_setpoints_before_writing(self):
        with self.assertRaisesRegex(ValueError, "explicit"):
            self.guard.prepare(self.control, [70, 70, None, None], control_engine="software")
        self.assertEqual(self.control.writes, [])
        for bad in ([69, 71, 49, None], [69, float("nan"), None, None], [69, 71]):
            with self.assertRaises(ValueError):
                self.guard.prepare(self.control, [70, 70, None, None], control_engine="software", operating_setpoints=bad)
        self.assertEqual(self.control.writes, [])

    def test_internal_legacy_rejects_hidden_operating_bias(self):
        with self.assertRaisesRegex(ValueError, "Legacy"):
            self.guard.prepare(self.control, [25, 25, None, None], operating_setpoints=[24, 26, None, None])
        self.assertEqual(self.control.writes, [])

    def test_optimized_classic_uses_heater_sensor_and_keeps_shared_algorithm(self):
        self.guard.prepare(self.control, [70, 70, None, None], now=0, mode="hold",
                           control_engine="classic", operating_setpoints=[69, 71, None, None])
        self.control.channels[0]["sp"], self.control.channels[1]["sp"] = 69, 71
        self.guard.arm(self.control, now=0)
        self.control.values(69.5, 65, 50, 50)
        self.tick(0)
        snap = self.guard.snapshot(0)["temperature"]["control"]
        self.assertEqual(snap["feedback_channel"], 2)
        self.assertEqual(snap["feedback_pv"], 65)
        self.assertEqual(snap["feedback_basis"], "channel")
        from control import ALGORITHM_VERSION
        self.assertEqual(snap["algorithm"], ALGORITHM_VERSION)
        self.control.values(65, 70.6, 50, 50)
        self.tick(1)
        self.assertTrue(self.control.channels[1]["output_disabled"])

    def test_classic_initial_conflict_selects_stable_local_tie_break(self):
        self.guard.prepare(self.control, [70, 70, None, None], now=0, mode="hold",
                           control_engine="classic", operating_setpoints=[69, 71, None, None])
        self.control.channels[0]["sp"], self.control.channels[1]["sp"] = 69, 71
        self.guard.arm(self.control, now=0)
        self.control.values(72, 68, 50, 50)
        self.tick(0)
        self.assertFalse(self.control.channels[1]["output_disabled"])
        diag = self.guard.snapshot(0)["temperature"]["control"]
        self.assertTrue(diag["sensor_direction_conflict"])
        self.assertTrue(diag["feedback_conflict"])
        self.assertEqual(diag["feedback_channel"], 2)
        self.assertEqual(diag["feedback_selection_reason"], "heating_only_experiment")
        self.control.values(70.2, 68, 50, 50)  # CH1 is now nearer; retain CH2.
        self.tick(1)
        self.assertFalse(self.control.channels[1]["output_disabled"])
        self.assertEqual(self.guard.snapshot(1)["temperature"]["control"]["feedback_channel"], 2)

    def test_classic_temperature_does_not_switch_to_forbidden_compressor_feedback(self):
        self.guard.prepare(self.control, [70, 70, None, None], now=0, mode="hold",
                           control_engine="classic", operating_setpoints=[69, 71, None, None])
        self.control.channels[0]["sp"], self.control.channels[1]["sp"] = 69, 71
        self.guard.arm(self.control, now=0)
        pair = self.guard.pairs[0]
        pair.feedback_channel, pair.control_direction = 2, -1
        pair.control.target, pair.control.last_time, pair.control.last_pv = 70, 0, 70.4
        observed = []
        original = pair.control.change_feedback_sensor
        def track(offset=None):
            observed.append(offset)
            original(offset)
        pair.control.change_feedback_sensor = track
        self.control.values(70.3, 70.8, 50, 50)
        self.tick(1)
        self.assertEqual(observed, [])
        self.assertEqual(pair.control.diagnostics["feedback_channel"], 2)
        self.assertTrue(self.control.channels[0]["output_disabled"])

    def test_classic_single_does_not_mark_conflicting_sensor_average_as_reached(self):
        self.guard.prepare(self.control, [70, 70, None, None], now=0, mode="single",
                           control_engine="classic", operating_setpoints=[69, 71, None, None])
        self.control.channels[0]["sp"], self.control.channels[1]["sp"] = 69, 71
        self.control.values(72, 68, 50, 50)
        self.guard.arm(self.control, now=0)
        self.tick(0)
        self.assertFalse(self.guard.snapshot(0)["temperature"]["reached"])
        self.assertFalse(self.control.channels[1]["output_disabled"])
        self.control.values(73, 70.2, 50, 50)
        self.tick(1)
        self.assertTrue(self.guard.snapshot(1)["temperature"]["reached"])
        self.assertEqual(self.guard.snapshot(1)["temperature"]["control"]["feedback_pv"], 70.2)
        self.assertTrue(all(c["output_disabled"] for c in self.control.channels))

    def test_software_uses_mean_for_control_and_explicit_device_sp_for_health(self):
        self.ready()
        self.control.values(68, 60, 50, 50)
        self.tick(0)
        self.assertFalse(self.control.channels[1]["output_disabled"])
        self.assertTrue(self.control.channels[0]["output_disabled"])
        snap = self.guard.snapshot(0)
        self.assertEqual(snap["control_engine"], "software")
        self.assertEqual(snap["operating_setpoints"], [69, 71, None, None])
        self.assertEqual(snap["temperature"]["target"], 70)
        self.assertTrue(snap["temperature"]["difference_warning"])
        self.assertEqual(snap["temperature"]["control"]["demand"], 1)
        self.control.channels[1]["sp"] = 70
        with self.assertRaisesRegex(InterlockFault, "operating"):
            self.tick(1)

    def test_software_regular_dwell_hard_stop_and_reversal_off_interval(self):
        self.ready()
        self.control.values(65, 65, 50, 50)
        self.tick(0)
        self.control.channels[1]["output"] = 100
        self.control.values(70.2, 70.2, 50, 50)
        self.tick(1)
        # Heater ON duration is adaptive; PI may end it before five seconds.
        self.assertTrue(self.control.channels[1]["output_disabled"])
        self.control.values(71, 71, 50, 50)
        self.tick(2)
        self.assertTrue(all(c["output_disabled"] for c in self.control.channels))
        self.assertEqual(self.guard.cooldowns(2)["temperature"], 4)
        self.control.values(75, 75, 50, 50)
        self.tick(6.9)
        self.assertTrue(all(c["output_disabled"] for c in self.control.channels))
        self.tick(7)
        # Compressor remains off even for a large opposite demand after dwell.
        self.assertTrue(self.control.channels[0]["output_disabled"])
        self.assertTrue(self.control.channels[1]["output_disabled"])

    def test_software_single_latches_only_measured_arrival_then_does_not_restart(self):
        self.ready(mode="single")
        self.control.values(65, 65, 50, 50)
        self.tick(0)
        self.control.values(70, 70, 50, 50)
        self.tick(1)
        self.assertTrue(self.guard.snapshot(1)["temperature"]["reached"])
        self.control.values(65, 65, 50, 50)
        self.tick(100)
        self.assertTrue(all(c["output_disabled"] for c in self.control.channels))

    def test_single_coast_crossing_is_reached_even_when_sample_skips_target_band(self):
        self.ready(mode="single")
        self.control.values(68, 68, 50, 50)
        self.tick(0)
        self.control.channels[1]["output"] = 100
        for t, value in ((1, 68.3), (2, 68.6), (3, 68.9), (4, 69.2), (5, 69.5)):
            self.control.values(value, value, 50, 50)
            self.tick(t)
        self.assertTrue(self.control.channels[1]["output_disabled"])
        self.control.values(70.4, 70.4, 50, 50)
        self.tick(6)
        self.assertTrue(self.guard.snapshot(6)["temperature"]["reached"])

    def test_single_apply_opposite_target_does_not_reuse_old_reach_direction(self):
        self.ready(mode="single")
        self.control.values(60, 60, 50, 50)
        self.tick(0)
        self.guard.suspend_pairs(self.control, ["temperature"], now=1)
        self.control.channels[0]["sp"], self.control.channels[1]["sp"] = 49, 51
        self.guard.reconfigure(self.control, [50, 50, None, None], ["temperature"], now=1,
                               operating_setpoints=[49, 51, None, None])
        self.tick(2)
        self.assertFalse(self.guard.snapshot(2)["temperature"]["reached"])
        self.assertEqual(self.guard.pairs[0].single_direction, -1)  # Passive cooling direction.

    def test_software_reconfigure_resets_changed_pair_and_preserves_other_state(self):
        self.ready(targets=[70, 70, 60, 60], operating=[69, 71, 55, 65])
        self.control.values(65, 65, 45, 45)
        # Preserve an already warranted humidity correction across a T-only
        # edit. Supply its required paired-temperature observation history,
        # rather than assuming an unobserved cold-start mist permission.
        humidity_model = self.guard.pairs[1].control.response_model
        humidity_model.environment_samples = [(float(t), 65.) for t in range(-60, 1)]
        self.assertTrue(humidity_model.compensation_ready(0.))
        self.tick(0)
        humidity_control = self.guard.pairs[1].control
        self.guard.suspend_pairs(self.control, ["temperature"], now=1)
        self.control.channels[0]["sp"], self.control.channels[1]["sp"] = 49, 51
        self.guard.reconfigure(self.control, [50, 50, 60, 60], ["temperature"], now=1,
                               operating_setpoints=[49, 51, 55, 65])
        self.assertIs(self.guard.pairs[1].control, humidity_control)
        self.assertFalse(self.control.channels[3]["output_disabled"])
        self.assertEqual(self.guard.pairs[0].control.integral, 0)
        self.assertEqual(self.guard.snapshot(1)["operating_setpoints"], [49, 51, 55, 65])

    def test_software_mutual_exclusion_sensor_and_stop_faults_still_apply(self):
        self.ready()
        self.control.channels[0]["output_disabled"] = False
        self.control.channels[1]["output_disabled"] = False
        with self.assertRaisesRegex(InterlockFault, "mutual exclusion"):
            self.tick(0)
        self.control = FakeController()
        self.guard = InterlockSupervisor(clock=self.clock)
        self.ready()
        self.control.channels[0]["sensor_error"] = "HH"
        with self.assertRaisesRegex(InterlockFault, "invalid sensor"):
            self.tick(0)

    def test_optimized_unused_invalid_sensors_do_not_interrupt_selected_pair(self):
        for engine in ("classic", "software"):
            with self.subTest(engine=engine):
                self.control, self.guard = FakeController(), InterlockSupervisor(clock=self.clock)
                self.control.channels[2].update(pv=None, sensor_error="HH")
                self.control.channels[3].update(pv=float("nan"), sensor_error=None)
                self.guard.prepare(self.control, [70, 70, None, None], now=0, mode="hold",
                                   control_engine=engine, operating_setpoints=[69, 71, None, None])
                self.control.channels[0]["sp"], self.control.channels[1]["sp"] = 69, 71
                self.guard.arm(self.control, now=0)
                self.tick(0)
                self.assertFalse(self.control.channels[1]["output_disabled"])
                self.assertTrue(self.control.channels[2]["output_disabled"])
                self.assertTrue(self.control.channels[3]["output_disabled"])
                self.assertIsNone(self.guard.snapshot(0)["humidity"]["mean_pv"])
                self.tick(1)
                self.assertTrue(self.guard.armed)

    def test_invalid_unselected_sensor_never_excuses_unselected_output_or_bad_identity(self):
        self.ready()
        self.control.channels[2].update(pv=None, sensor_error="HH", output_disabled=False)
        with self.assertRaisesRegex(InterlockFault, "unselected humidity"):
            self.tick(0)
        self.control, self.guard = FakeController(), InterlockSupervisor(clock=self.clock)
        self.ready()
        self.control.channels[3]["id"] = 3
        with self.assertRaisesRegex(InterlockFault, "identity"):
            self.tick(0)

    def test_new_selected_pair_must_be_valid_at_reconfigure(self):
        self.ready()
        self.control.channels[2].update(pv=None, sensor_error="HH")
        self.guard.suspend_pairs(self.control, ["humidity"], now=0)
        self.control.channels[2]["sp"], self.control.channels[3]["sp"] = 45, 55
        with self.assertRaisesRegex(InterlockFault, "invalid sensor"):
            self.guard.reconfigure(self.control, [70, 70, 50, 50], ["humidity"], now=1,
                                   operating_setpoints=[69, 71, 45, 55])

    def test_classic_conflict_uses_available_heater_local_feedback(self):
        self.guard.prepare(self.control, [70, 70, None, None], now=0, mode="single",
                           control_engine="classic", operating_setpoints=[69, 71, None, None])
        self.control.channels[0]["sp"], self.control.channels[1]["sp"] = 69, 71
        self.control.values(70.6, 67, 50, 50)  # Mean requests heat; local CH1 is nearer.
        self.guard.arm(self.control, now=0)
        self.tick(0)
        diag = self.guard.snapshot(0)["temperature"]["control"]
        self.assertEqual(diag["feedback_channel"], 2)
        self.assertEqual(diag["feedback_pv"], 67)
        self.assertEqual(diag["feedback_selection_reason"], "heating_only_experiment")
        self.assertTrue(self.control.channels[0]["output_disabled"])
        self.assertFalse(self.control.channels[1]["output_disabled"])
        self.control.values(69.8, 70.2, 50, 50)
        self.tick(1)
        self.assertTrue(self.guard.snapshot(1)["temperature"]["reached"])

    def test_classic_single_passively_approaches_lower_target_on_heater_sensor(self):
        self.guard.prepare(self.control, [70, 70, None, None], now=0, mode="single",
                           control_engine="classic", operating_setpoints=[69, 71, None, None])
        self.control.channels[0]["sp"], self.control.channels[1]["sp"] = 69, 71
        self.control.values(68, 71, 50, 50)
        self.guard.arm(self.control, now=0)
        self.tick(0)
        diag = self.guard.snapshot(0)["temperature"]["control"]
        self.assertFalse(self.guard.snapshot(0)["temperature"]["reached"])
        self.assertEqual(diag["feedback_pv"], 71)
        self.assertEqual(diag["feedback_selection_reason"], "heating_only_experiment")
        self.assertTrue(all(c["output_disabled"] for c in self.control.channels))
        self.control.values(68, 69.8, 50, 50)
        self.tick(1)
        self.assertTrue(self.guard.snapshot(1)["temperature"]["reached"])

    def test_rh_identification_robust_to_temperature_quantization_and_pwm(self):
        self.ready(targets=[70, 70, 50, 50], operating=[69, 71, 45, 55])
        allowed = []
        for t in range(221):
            pv = round(70 + .11 * math.sin(2 * math.pi * t / 13), 1)
            self.control.values(pv, pv, 50, 50)
            self.tick(t)
            diag = self.guard.snapshot(t)["humidity"]["control"]
            allowed.append(diag["identification_allowed"])
        # Fresh synchronized temperature coverage permits compensated learning
        # before the conservative raw-temperature supervisor gate opens.
        self.assertFalse(any(allowed[:45]))
        self.assertTrue(all(allowed[50:60]))
        windows = [sum(allowed[t:t + 50]) / 50 >= .9 for t in range(60, 172)]
        self.assertGreaterEqual(sum(windows) / len(windows), .8)
        self.assertLess(abs(diag["temperature_trend_per_s"]), .5 / 60)

    def test_rh_gate_observes_unselected_temperature_and_ignores_classic_reset_slope(self):
        self.guard.prepare(self.control, [None, None, 50, 50], now=0, mode="hold",
                           control_engine="classic", operating_setpoints=[None, None, 45, 55])
        self.control.channels[2]["sp"], self.control.channels[3]["sp"] = 45, 55
        self.guard.arm(self.control, now=0)
        for t in range(121):
            self.control.values(round(20 + .04 * t, 1), round(20 + .04 * t, 1), 49, 49)
            if t % 7 == 0:
                self.guard.pairs[0].control.change_feedback_sensor()
            self.tick(t)
            diag = self.guard.snapshot(t)["humidity"]["control"]
            self.assertFalse(self.guard._temperature_gate["allowed"])
            self.assertEqual(diag["identification_allowed"], t >= 45)
        self.assertEqual(diag["identification_gate_reason"], "temperature_ramp_compensated")
        self.assertFalse(self.guard.pairs[1].control.response_model.fits)
        self.assertGreater(diag["temperature_trend_per_s"], .03)
        self.assertTrue(self.guard.armed)

    def test_rh_temperature_apply_preserves_compensated_history_with_raw_gate_holdoff(self):
        self.ready(targets=[70, 70, 50, 50], operating=[69, 71, 45, 55])
        for t in range(81):
            self.control.values(70, 70, 50, 50)
            self.tick(t)
        self.assertTrue(self.guard.snapshot(80)["humidity"]["control"]["identification_allowed"])
        self.guard.suspend_pairs(self.control, ["temperature"], now=80)
        self.control.channels[0]["sp"], self.control.channels[1]["sp"] = 70, 72
        self.guard.reconfigure(self.control, [71, 71, 50, 50], ["temperature"], now=80,
                               operating_setpoints=[70, 72, 45, 55])
        for t in range(81, 140):
            self.control.values(71, 71, 50, 50)
            self.tick(t)
            diag=self.guard.snapshot(t)["humidity"]["control"]
            self.assertFalse(self.guard._temperature_gate["allowed"])
            self.assertTrue(diag["identification_allowed"])
            self.assertIn(diag["identification_gate_reason"],
                          ("temperature_ramp_compensated","temperature_small_cycle_compensated"))
            self.assertFalse(self.guard.pairs[1].control.response_model.fits)
        self.tick(140)
        self.assertTrue(self.guard.snapshot(140)["humidity"]["control"]["identification_allowed"])

    def test_rh_gate_allows_bounded_quantized_low_temperature_hold_cycles(self):
        for target, amplitude, period in ((30., .45, 65.), (40., .23, 35.), (40., .35, 40.)):
            with self.subTest(target=target, amplitude=amplitude):
                self.setUp()
                self.ready(targets=[target, target, 50, 50],
                           operating=[target-1, target+1, 45, 55])
                allowed = []
                for t in range(601):
                    pv = round(target + amplitude * math.sin(2*math.pi*t/period), 1)
                    self.control.values(pv, pv, 50, 50)
                    self.tick(t)
                    allowed.append(self.guard._temperature_gate["allowed"])
                windows = [sum(allowed[t:t+50])/50 >= .9 for t in range(300, 550)]
                self.assertGreaterEqual(sum(windows)/len(windows), .95)

    def test_rh_gate_rejects_active_warmup_and_sustained_slow_drift(self):
        self.ready(targets=[40, 40, 50, 50], operating=[39, 41, 45, 55])
        for t in range(601):
            pv = round(20 + .02*t + .05*math.sin(t), 1)
            self.control.values(pv, pv, 50, 50)
            self.tick(t)
            self.assertFalse(self.guard._temperature_gate["allowed"])
        self.setUp()
        self.ready(targets=[40, 40, 50, 50], operating=[39, 41, 45, 55])
        for t in range(601):
            pv = round(39.2 + .2*t/60., 1)
            self.control.values(pv, pv, 50, 50)
            self.tick(t)
            if t >= 240:
                self.assertFalse(self.guard._temperature_gate["allowed"])

    def test_small_correlated_temperature_cycles_keep_learning_without_false_gain(self):
        for coupling, delay in ((-.8, 0), (-.8, 10), (-1.5, 20), (.8, 10)):
            with self.subTest(coupling=coupling, delay=delay):
                self.setUp()
                self.ready(targets=[40, 40, 50, 50], operating=[39, 41, 45, 55])
                for t in range(421):
                    temp = round(40 + .35*math.sin(2*math.pi*t/40), 1)
                    rh = round(50 + coupling*.35*math.sin(2*math.pi*(t-delay)/40), 1)
                    self.control.values(temp, temp, rh, rh)
                    self.tick(t)
                self.assertTrue(self.guard._temperature_gate["allowed"])
                self.assertFalse(self.guard.pairs[1].control.response_model.fits)

    def test_existing_rh_response_does_not_freeze_pi_from_incidental_cycle_correlation(self):
        self.ready(targets=[40, 40, 50, 50], operating=[39, 41, 45, 55])
        model = self.guard.pairs[1].control.response_model
        model.fits = {direction: dict(gain=.15, delay_s=8., tau_s=10., drift_per_s=0.)
                      for direction in (-1, 1)}
        allowed = []
        for t in range(421):
            change = .35*math.sin(2*math.pi*t/40)
            temp, rh = round(40+change, 1), round(50-.8*change, 1)
            self.control.values(temp, temp, rh, rh)
            self.tick(t)
            if t >= 240:
                allowed.append(self.guard._temperature_gate["allowed"])
        self.assertGreaterEqual(sum(allowed)/len(allowed), .95)
        self.assertGreater(abs(self.guard._temperature_gate["thermal_correlation"]), .65)

    def test_zero_output_local_ceiling_is_warning_not_fault_or_missing_response(self):
        self.ready()
        self.control.channels[1]["parameters"] = {"hy": .1}
        self.control.values(65, 65, 50, 50)
        self.tick(0)
        for t in range(1, 8):
            self.control.values(67, 71, 50, 50)  # Mean69 callsheat, CH2localceiling blocks it.
            self.tick(t)
        diag = self.guard.snapshot(7)["temperature"]["control"]
        self.assertEqual(diag["output_block_reason"], "device_ceiling")
        self.assertTrue(diag["authority_limited"])
        self.assertLess(diag["authority_margin"], 0)
        self.assertIn("limiting output", diag["warning"].lower())
        self.assertFalse(diag["learning"])
        self.assertTrue(self.guard.armed)
        self.assertIsNone(self.guard.fault)

    def test_zero_output_below_ceiling_is_distinct_unresponsive_warning(self):
        self.ready()
        self.control.channels[1]["parameters"] = {"hy": .1}
        self.control.values(65, 65, 50, 50)
        self.tick(0)
        for t in range(1, 8):
            self.tick(t)
        diag = self.guard.snapshot(7)["temperature"]["control"]
        self.assertEqual(diag["output_block_reason"], "not_responding")
        self.assertFalse(diag["authority_limited"])
        self.assertIn("not responding", diag["warning"].lower())
        self.assertTrue(self.guard.armed)

    def test_explicit_prepare_retries_unconfirmed_response_without_erasing_dose_or_observation(self):
        self.ready(targets=[70, 70, 50, 50], operating=[69, 71, 45, 55])
        response = self.guard.pairs[1].control.response_model
        response.set_regime(50.)
        response.transition(1, 0., 40.)
        response.transition(0, 5., 40.)
        response.history = [(0., 5., 1, 1., response.generation)]
        response.latest_pv = 40.
        response.pilot.update(clean_retries=8, unsupported=True)
        old_history = list(response.history)
        old_samples = list(response.pilot["samples"])
        self.guard.quiesce(self.control.read_snapshot(), now=10)
        self.guard.prepare(self.control, [70, 70, 50, 50], now=20, mode="hold",
                           control_engine="software", operating_setpoints=[69, 71, 45, 55])
        self.assertIs(self.guard.pairs[1].control.response_model, response)
        self.assertEqual(response.pilot["clean_retries"], 0)
        self.assertFalse(response.pilot["unsupported"])
        self.assertEqual(response.history, old_history)
        self.assertEqual(response.pilot["samples"], old_samples)
        self.assertEqual(response.pilot["start"], 0.)
        self.assertEqual(response.pilot["off_time"], 5.)
        self.assertEqual(response.pilot["phase"], "observe")
        self.assertEqual(response.gate(1, 0, 20)[0], 0, "A retry must not erase remaining observation")

    def test_live_apply_does_not_refill_unconfirmed_response_retry_budget(self):
        self.ready(targets=[70, 70, 50, 50], operating=[69, 71, 45, 55])
        response = self.guard.pairs[1].control.response_model
        response.set_regime(50.)
        response.transition(1, 0., 40.)
        response.transition(0, 5., 40.)
        response.pilot.update(clean_retries=8, unsupported=True)
        self.guard.suspend_pairs(self.control, ["humidity"], now=10)
        self.control.channels[2]["sp"], self.control.channels[3]["sp"] = 50, 60
        self.guard.reconfigure(self.control, [70, 70, 55, 55], ["humidity"], now=10,
                               operating_setpoints=[69, 71, 50, 60])
        self.assertIs(self.guard.pairs[1].control.response_model, response)
        self.assertEqual(response.pilot["clean_retries"], 8)
        self.assertTrue(response.pilot["unsupported"])


if __name__ == "__main__":
    unittest.main()
