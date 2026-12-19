"""Pair shutdown ordering and failure behavior with a fake controller only."""
import unittest

from test_interlock import Clock, FakeController, InterlockFault, InterlockInterrupted, InterlockSupervisor


class PulseStopPriorityTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.stopping = False
        self.device = FakeController()
        self.guard = InterlockSupervisor(lambda: self.stopping, clock=self.clock)
        self.guard.prepare(self.device, [25, 25, 50, 50], now=0, mode="hold")
        self.guard.arm(self.device, now=0)

    def start_humidity(self, channel):
        self.device.values(25, 25, *([46, 46] if channel == 4 else [54, 54]))
        self.guard.tick(self.device, now=0)
        self.assertEqual(self.guard.pairs[1].active_channel, channel)
        self.device.writes.clear()
        self.device.values(25, 25, 50, 50)
        self.clock.now = 1

    def test_active_channel_disabled_first_in_both_directions(self):
        for channel, opposite in ((3, 4), (4, 3)):
            with self.subTest(channel=channel):
                self.setUp()
                self.start_humidity(channel)
                self.guard.tick(self.device, now=1)
                self.assertEqual(self.device.writes, [(channel, True), (opposite, True)])
                self.assertTrue(all(c["output_disabled"] for c in self.device.channels[2:]))
                self.assertIsNone(self.guard.pairs[1].active_channel)
                self.assertEqual(self.guard.cooldowns(1)["humidity"], 5.)

    def test_unknown_active_channel_preserves_original_order(self):
        self.device.writes.clear()
        self.guard._disable_pair(self.device, self.guard.pairs[1], 0, 0)
        self.assertEqual(self.device.writes, [(3, True), (4, True)])

    def test_first_write_failure_latches_fault_and_retains_activity(self):
        self.start_humidity(4)
        self.device.fail = (4, True)
        with self.assertRaises(InterlockFault):
            self.guard.tick(self.device, now=1)
        self.assertEqual(self.device.writes, [(4, True)])
        self.assertFalse(self.guard.armed)
        self.assertIsNotNone(self.guard.fault)
        self.assertEqual(self.guard.pairs[1].active_channel, 4)
        self.assertTrue(self.guard.pairs[1].may_be_active)

    def test_unconfirmed_disable_latches_fault_without_off_ledger(self):
        self.start_humidity(4)
        self.device.ignore = (4, True)
        with self.assertRaises(InterlockFault):
            self.guard.tick(self.device, now=1)
        self.assertEqual(self.device.writes, [(4, True), (3, True)])
        self.assertFalse(self.guard.armed)
        self.assertEqual(self.guard.pairs[1].active_channel, 4)
        self.assertTrue(self.guard.pairs[1].may_be_active)
        self.assertEqual(self.guard.pairs[1].blocked_until, 0.)

    def test_stop_after_first_disable_interrupts_without_enable_or_off_ledger(self):
        self.start_humidity(4)
        self.device.after_write = lambda *_: setattr(self, "stopping", True)
        with self.assertRaises(InterlockInterrupted):
            self.guard.tick(self.device, now=1)
        self.assertEqual(self.device.writes, [(4, True)])
        self.assertFalse(self.guard.armed)
        self.assertEqual(self.guard.pairs[1].active_channel, 4)
        self.assertTrue(self.guard.pairs[1].may_be_active)
        self.assertEqual(self.guard.pairs[1].blocked_until, 0.)

    def test_lost_final_readback_latches_fault_and_retains_activity(self):
        self.start_humidity(4)
        def fail_final_read(channel, disabled):
            if channel == 3:
                self.device.fail = "read"
        self.device.after_write = fail_final_read
        with self.assertRaises(InterlockFault):
            self.guard.tick(self.device, now=1)
        self.assertEqual(self.device.writes, [(4, True), (3, True)])
        self.assertFalse(self.guard.armed)
        self.assertEqual(self.guard.pairs[1].active_channel, 4)
        self.assertTrue(self.guard.pairs[1].may_be_active)
        self.assertEqual(self.guard.pairs[1].blocked_until, 0.)


if __name__ == "__main__":
    unittest.main()
