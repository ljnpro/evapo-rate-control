"""Bounded OFF recovery uses synthetic serial replies; no port is opened."""
import unittest
from unittest.mock import patch

from test_protocol import FakeSerial, p, response, snapshot_payload


def frame(*enabled):
    payload = bytearray(snapshot_payload(flags=0x41))
    for channel in enabled:
        payload[2 + 6 * (channel - 1) + 5] &= ~0x40
    return response(bytes(payload))


class OffRecoveryTests(unittest.TestCase):
    def controller(self, replies):
        controller = p.SerialController("COM_TEST")
        controller._serial = FakeSerial(replies)
        return controller

    def test_lost_echo_already_off_needs_no_reassertion(self):
        controller = self.controller([b"", frame()])
        channels = controller.set_output_disabled(3, True)
        self.assertTrue(channels[2]["output_disabled"])
        self.assertEqual(len(controller._serial.writes), 2)
        self.assertEqual(controller.output_recovery_history[-1]["status"], "confirmed_by_readback")

    def test_fresh_still_on_reassertion_proves_off_even_with_stop_pending(self):
        off = p.build_write(1, 0x103, 1)
        for stop_pending in (False, True):
            for echo in (off, b""):
                with self.subTest(stop_pending=stop_pending, echo=echo):
                    controller = self.controller([b"", frame(3), echo, frame()])
                    controller.read_retry_allowed = lambda: not stop_pending
                    with patch.object(p.time, "sleep") as sleep:
                        channels = controller.set_output_disabled(3, True)
                    self.assertTrue(channels[2]["output_disabled"])
                    self.assertEqual(controller._serial.writes, [off, p.build_read(1, 0xFE)] * 2)
                    sleep.assert_any_call(.05)
                    history = controller.output_recovery_history[-1]
                    self.assertEqual(history["off_reassertions"], 1)
                    self.assertEqual(history["status"], "confirmed_off_after_reassertion")
                    self.assertIn("FC06 register 0x0103", history["error"])

    def test_stop_arriving_during_quiet_gap_cannot_veto_off(self):
        off = p.build_write(1, 0x103, 1)
        controller = self.controller([b"", frame(3), off, frame()])
        stopped = [False]
        controller.read_retry_allowed = lambda: not stopped[0]
        def sleep(duration):
            if duration == .05:
                stopped[0] = True
        with patch.object(p.time, "sleep", side_effect=sleep):
            self.assertTrue(controller.set_output_disabled(3, True)[2]["output_disabled"])
        self.assertTrue(stopped[0])
        self.assertEqual([request for request in controller._serial.writes if request[1] == 6], [off, off])

    def test_repeated_failure_remains_original_hard_timeout_and_is_bounded(self):
        off = p.build_write(1, 0x103, 1)
        for echo in (off, b""):
            controller = self.controller([b"", frame(3), echo, frame(3), off, frame()])
            with patch.object(p.time, "sleep"), self.assertRaises(p.SerialResponseTimeout) as caught:
                controller.set_output_disabled(3, True)
            self.assertIn("FC06 register 0x0103", str(caught.exception))
            self.assertIsInstance(caught.exception.__cause__, TimeoutError)
            self.assertIn("remains enabled", " ".join(caught.exception.__notes__))
            self.assertEqual(len(controller._serial.writes), 4)
            self.assertEqual(controller.output_recovery_history[-1]["status"], "unconfirmed")
            self.assertFalse(controller._channels[2]["output_disabled"])

    def test_unknown_corrupt_wrong_address_and_bad_length_cannot_prove_off(self):
        off = p.build_write(1, 0x103, 1)
        good = frame()
        bad = (b"", good[:-1] + bytes([good[-1] ^ 1]),
               response(snapshot_payload(flags=0x41), addr=2), response(b"short"))
        for reply in bad:
            with self.subTest(reply=reply):
                controller = self.controller([b"", frame(3), off, reply, good])
                with patch.object(p.time, "sleep"), self.assertRaises(p.SerialResponseTimeout) as caught:
                    controller.set_output_disabled(3, True)
                self.assertIn("OFF reassertion did not confirm", " ".join(caught.exception.__notes__))
                self.assertEqual(len(controller._serial.writes), 4)
                self.assertEqual(controller.output_recovery_history[-1]["status"], "unconfirmed")
                self.assertFalse(controller._channels[2]["output_disabled"])

    def test_invalid_initial_readback_never_replays_off(self):
        controller = self.controller([b"", response(snapshot_payload(flags=0x41), addr=2), frame()])
        with self.assertRaises(p.SerialResponseTimeout):
            controller.set_output_disabled(3, True)
        self.assertEqual(len(controller._serial.writes), 2)

    def test_foreign_enabled_state_and_real_pv_remain_visible_to_interlock(self):
        off = p.build_write(1, 0x103, 1)
        controller = self.controller([b"", frame(3), off, frame(1, 4)])
        with patch.object(p.time, "sleep"):
            channels = controller.set_output_disabled(3, True)
        self.assertEqual([c["output_disabled"] for c in channels], [False, True, True, False])
        self.assertEqual([c["pv"] for c in channels], [-21.5, 22., 22., 22.])
        self.assertEqual([c["id"] for c in channels], [1, 2, 3, 4])
        history = controller.output_recovery_history
        history[0]["status"] = "tampered"
        self.assertEqual(controller.output_recovery_history[0]["status"], "confirmed_off_after_reassertion")

    def test_enable_is_never_reasserted_when_its_echo_is_lost(self):
        for enabled in ((), (1,)):
            controller = self.controller([b"", frame(*enabled), frame()])
            expected = p.SafeEnableDeferred if not enabled else p.SerialResponseTimeout
            with self.assertRaises(expected):
                controller.set_output_disabled(2, False)
            self.assertEqual(len(controller._serial.writes), 2)
            self.assertEqual(controller.output_recovery_history[0]["off_reassertions"], 0)

    def test_successful_recovery_logs_durable_evidence_only_after_proof(self):
        off = p.build_write(1, 0x103, 1)
        for reasserted in (False, True):
            replies = [b"", frame(3), off, frame()] if reasserted else [b"", frame()]
            controller = self.controller(replies)
            with patch.object(p.time, "sleep"), self.assertLogs(p.__name__, level="INFO") as logs:
                controller.set_output_disabled(3, True)
            self.assertEqual(len(logs.output), 1)
            for text in ("channel=3", "disabled=True", "status=confirmed_",
                         f"off_reassertions={int(reasserted)}", "original_error=COM_TEST", "FC06 register 0x0103"):
                self.assertIn(text, logs.output[0])
        controller = self.controller([b"", frame(3), off, frame(3)])
        with patch.object(p.time, "sleep"), self.assertNoLogs(p.__name__, level="INFO"):
            with self.assertRaises(p.SerialResponseTimeout):
                controller.set_output_disabled(3, True)

    def test_valid_off_echo_lost_fe_recovers_with_one_logged_read_and_full_snapshot(self):
        off = p.build_write(1, 0x103, 1)
        controller = self.controller([off, b"", frame(1, 4)])
        with patch.object(p.time, "sleep") as sleep, self.assertLogs(p.__name__, level="INFO") as logs:
            channels = controller.set_output_disabled(3, True)
        self.assertEqual(controller._serial.writes, [off, p.build_read(1, 0xFE), p.build_read(1, 0xFE)])
        sleep.assert_any_call(.05)
        self.assertEqual([c["output_disabled"] for c in channels], [False, True, True, False])
        self.assertEqual([c["pv"] for c in channels], [-21.5, 22., 22., 22.])
        self.assertEqual([c["id"] for c in channels], [1, 2, 3, 4])
        self.assertEqual(controller.output_recovery_history[0]["status"], "confirmed_off_after_readback_retry")
        self.assertEqual(controller.output_recovery_history[0]["off_reassertions"], 0)
        self.assertEqual(len(logs.output), 1)
        for text in ("channel=3", "disabled=True", "status=confirmed_off_after_readback_retry",
                     "off_reassertions=0", "original_error=COM_TEST", "FC03 register 0x00FE"):
            self.assertIn(text, logs.output[0])

    def test_valid_off_echo_retry_failure_preserves_first_fe_timeout_and_uncertainty(self):
        off = p.build_write(1, 0x103, 1)
        good = frame()
        for second in (b"", good[:-1] + bytes([good[-1] ^ 1]),
                       response(snapshot_payload(flags=0x41), addr=2), response(b"short")):
            with self.subTest(second=second):
                controller = self.controller([off, b"\x01", second, good])
                with patch.object(p.time, "sleep"), self.assertNoLogs(p.__name__, level="INFO"):
                    with self.assertRaises(p.SerialResponseTimeout) as caught:
                        controller.set_output_disabled(3, True)
                self.assertIn("FC03 register 0x00FE", str(caught.exception))
                self.assertIn("Received 1/3 bytes", str(caught.exception))
                self.assertIsInstance(caught.exception.__cause__, TimeoutError)
                self.assertIn("reconciliation retry failed", " ".join(caught.exception.__notes__))
                self.assertEqual(len(controller._serial.writes), 3)
                self.assertEqual(controller._channels, [])
                self.assertEqual(controller.output_recovery_history[0]["status"], "unconfirmed")

    def test_valid_off_echo_retry_still_on_is_hard_mismatch_without_write_replay(self):
        off = p.build_write(1, 0x103, 1)
        controller = self.controller([off, b"", frame(3), off, frame()])
        with patch.object(p.time, "sleep"), self.assertNoLogs(p.__name__, level="INFO"):
            with self.assertRaisesRegex(RuntimeError, "not confirmed"):
                controller.set_output_disabled(3, True)
        self.assertEqual(controller._serial.writes, [off, p.build_read(1, 0xFE), p.build_read(1, 0xFE)])
        self.assertFalse(controller._channels[2]["output_disabled"])
        self.assertEqual(controller.output_recovery_history[0]["status"], "unconfirmed")

    def test_stop_before_or_during_backoff_suppresses_valid_off_echo_read_retry(self):
        off = p.build_write(1, 0x103, 1)
        for before_gap in (True, False):
            with self.subTest(before_gap=before_gap):
                controller = self.controller([off, b"\x01", frame()])
                checks = iter([False] if before_gap else [True, False])
                controller.read_retry_allowed = lambda: next(checks)
                with patch.object(p.time, "sleep") as sleep, self.assertNoLogs(p.__name__, level="INFO"):
                    with self.assertRaises(p.SerialResponseTimeout) as caught:
                        controller.set_output_disabled(3, True)
                self.assertIn("Received 1/3 bytes", str(caught.exception))
                self.assertEqual(controller._serial.writes, [off, p.build_read(1, 0xFE)])
                self.assertEqual(controller._channels, [])
                self.assertEqual(controller.output_recovery_history[0]["status"], "unconfirmed")
                if before_gap:
                    self.assertNotIn(unittest.mock.call(.05), sleep.call_args_list)
                else:
                    sleep.assert_any_call(.05)

    def test_valid_off_echo_invalid_first_readback_is_never_retried(self):
        off = p.build_write(1, 0x103, 1)
        good = frame()
        for first in (good[:-1] + bytes([good[-1] ^ 1]),
                      response(snapshot_payload(flags=0x41), addr=2), response(b"short")):
            with self.subTest(first=first):
                controller = self.controller([off, first, good])
                with self.assertNoLogs(p.__name__, level="INFO"):
                    with self.assertRaises(RuntimeError):
                        controller.set_output_disabled(3, True)
                self.assertEqual(controller._serial.writes, [off, p.build_read(1, 0xFE)])
                self.assertEqual(controller._channels, [])


if __name__ == "__main__":
    unittest.main()
