"""Protocol fixtures are derived from static code, never hardware captures."""
import importlib.util
import pathlib
import struct
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("protocol", ROOT / "app" / "protocol.py")
p = importlib.util.module_from_spec(spec)
spec.loader.exec_module(p)


def response(payload, addr=1, func=3):
    return p.with_crc(bytes([addr, func, len(payload)]) + payload)


def snapshot_payload(sp=400, flags=1):
    return b"\x00\x68" + b"".join(struct.pack(">hhBB", -215 if i == 0 else 220, sp, 50, flags) for i in range(4))


def parameter_payload():
    data = bytearray(124)
    data[1] = 104
    for i in range(4):
        for offset, value in {1: 400, 10: 1, 11: 9999, 12: -1999}.items():
            struct.pack_into(">h", data, 2 + (6 + 14 * i + offset) * 2, value)
    return bytes(data)


def parameters_with(registers):
    data = bytearray(parameter_payload())
    for register, value in registers.items():
        struct.pack_into(">h", data, 2 + register * 2, value)
    return bytes(data)


class FakeSerial:
    def __init__(self, replies):
        self.replies = list(replies)
        self.buffer = b""
        self.writes = []
        self.timeout = .4
        self.is_open = True
        self.reset_count = 0
    def reset_input_buffer(self):
        self.buffer = b""
        self.reset_count += 1
    def write(self, data):
        self.writes.append(data)
        self.buffer = self.replies.pop(0) if self.replies else b""
        return len(data)
    def read(self, n):
        # Deliberately partial OS reads exercise framed collection.
        n = min(n, 2)
        data, self.buffer = self.buffer[:n], self.buffer[n:]
        return data
    def flush(self):
        pass
    def close(self):
        self.is_open = False
    def open(self):
        self.is_open = True


class ProtocolTests(unittest.TestCase):
    def test_known_modbus_crc_vector_and_request(self):
        self.assertEqual(p.crc16(b"123456789"), 0x4B37)
        self.assertEqual(p.build_read(1, 0xFE), bytes.fromhex("01 03 00 FE 00 01 E5 FA"))
        self.assertEqual(p.build_write(1, 7, 400)[:6], bytes.fromhex("01 06 00 07 01 90"))
        self.assertEqual(p.build_write(1, 7, -215)[4:6], b"\xff\x29")

    def test_snapshot_signed_scaling_flags_and_sensor_errors(self):
        data = p.parse_snapshot(snapshot_payload(flags=0xD1))
        self.assertEqual(data[0]["pv"], -21.5)
        self.assertEqual(data[0]["sp"], 40)
        self.assertTrue(data[0]["output_disabled"])
        self.assertTrue(data[0]["alarm_disabled"])
        self.assertEqual(data[0]["alarm"], 1)
        self.assertEqual(p.parse_snapshot(snapshot_payload(flags=0x0B))[0]["decimals"], 1)
        bad = bytearray(snapshot_payload())
        bad[2:4] = b"\x7f\xff"
        self.assertIsNone(p.parse_snapshot(bytes(bad))[0]["pv"])
        self.assertEqual(p.parse_snapshot(bytes(bad))[0]["sensor_error"], "HH")

    def test_read_validation_corruption_truncation_address_function(self):
        good = response(snapshot_payload())
        self.assertEqual(p.validate_response(good, 1, 3), snapshot_payload())
        invalid = [good[:-1], good[:-2] + b"\x00\x00", response(snapshot_payload(), addr=2), response(snapshot_payload(), func=4), p.with_crc(b"\x01\x03\x01\x01\x02")]
        for frame in invalid:
            with self.subTest(frame=frame), self.assertRaises(RuntimeError):
                p.validate_response(frame, 1, 3)
        with self.assertRaisesRegex(RuntimeError, "exception code 2"):
            p.validate_response(p.with_crc(b"\x01\x83\x02"), 1, 3)
        with self.assertRaises(RuntimeError):
            p.parse_snapshot(snapshot_payload()[:-1])

    def test_only_confirmed_writes_and_no_broadcast(self):
        for register in (0, 1, 6, 8, 15, 0x100, 0x201, 0xFFFF):
            with self.assertRaises(ValueError):
                p.build_write(1, register, 1)
        for address in (0, 248, -1, True):
            with self.assertRaises(ValueError):
                p.build_read(address, 0xFE)
        with self.assertRaises(ValueError):
            p.build_write(1, 0x101, 2)

    def test_write_echo_must_match_entire_request(self):
        request = p.build_write(1, 0x101, 1)
        p.validate_response(request, 1, 6, request)
        wrong = p.build_write(1, 0x102, 1)
        with self.assertRaises(RuntimeError):
            p.validate_response(wrong, 1, 6, request)

    def test_parameters_channel_offsets_and_scale(self):
        params = p.parse_parameters(parameter_payload(), [1, 2, 3, 0])
        self.assertEqual([x["sp"] for x in params], [40, 4, .4, 400])
        self.assertEqual(params[0]["psl"], -199.9)
        with self.assertRaises(RuntimeError):
            p.parse_parameters(parameter_payload()[:-2], [1] * 4)

    def test_transport_partial_reads_and_stale_reset(self):
        ctl = p.SerialController("COM_TEST")
        fake = FakeSerial([response(snapshot_payload())])
        fake.buffer = b"stale previous bytes"
        ctl._serial = fake
        self.assertEqual(ctl.read_snapshot()[0]["sp"], 40)
        self.assertEqual(fake.reset_count, 1)
        self.assertEqual(fake.writes, [p.build_read(1, 0xFE)])

    def test_transport_truncated_timeout_and_wrong_echo(self):
        ctl = p.SerialController("COM_TEST")
        ctl._serial = FakeSerial([response(snapshot_payload())[:-4]])
        with self.assertRaisesRegex(RuntimeError, "truncated"):
            ctl.read_snapshot()
        ctl._serial = FakeSerial([p.build_write(1, 0x102, 1)])
        with self.assertRaisesRegex(RuntimeError, "echo"):
            ctl.set_output_disabled(1, True)
        self.assertEqual(len(ctl._serial.writes), 1)

    def test_read_timeout_retries_once_without_any_write_command(self):
        ctl = p.SerialController("COM_TEST")
        ctl._serial = FakeSerial([b"", response(snapshot_payload())])
        self.assertEqual(ctl.read_snapshot()[0]["sp"], 40)
        self.assertEqual(ctl._serial.writes, [p.build_read(1, 0xFE)] * 2)
        self.assertEqual(ctl._serial.reset_count, 2)

    def test_repeated_read_timeout_has_frame_details_and_is_bounded(self):
        ctl = p.SerialController("COM_TEST")
        ctl._serial = FakeSerial([b"", b"\x01\x03"])
        with self.assertRaises(p.SerialResponseTimeout) as caught:
            ctl.read_snapshot()
        message = str(caught.exception)
        for fragment in ("after one retry", "COM_TEST", "FC03", "0x00FE", "Received 0/3", "Received 2/3", "RX=01 03"):
            self.assertIn(fragment, message)
        self.assertEqual(len(ctl._serial.writes), 2)
        self.assertIsInstance(caught.exception.__cause__, p.SerialResponseTimeout)

    def test_stop_request_suppresses_read_retry(self):
        ctl = p.SerialController("COM_TEST")
        ctl.read_retry_allowed = lambda: False
        ctl._serial = FakeSerial([b"", response(snapshot_payload())])
        with self.assertRaises(p.SerialResponseTimeout):
            ctl.read_snapshot()
        self.assertEqual(ctl._serial.writes, [p.build_read(1, 0xFE)])

    def test_crc_address_and_modbus_errors_are_not_retried(self):
        good = response(snapshot_payload())
        for frame in (good[:-1] + bytes([good[-1] ^ 1]), response(snapshot_payload(), addr=2),
                      response(snapshot_payload(), func=4), p.with_crc(b"\x01\x83\x02")):
            with self.subTest(frame=frame):
                ctl = p.SerialController("COM_TEST")
                ctl._serial = FakeSerial([frame, good])
                with self.assertRaises(p.SerialTransactionError) as caught:
                    ctl.read_snapshot()
                self.assertNotIsInstance(caught.exception, p.SerialResponseTimeout)
                self.assertIn("FC03 register 0x00FE", str(caught.exception))
                self.assertIn("RX=", str(caught.exception))
                self.assertEqual(len(ctl._serial.writes), 1)

    def test_enable_returns_verified_snapshot_and_only_read_is_retried(self):
        ctl = p.SerialController("COM_TEST")
        write = p.build_write(1, 0x102, 0)
        payload = bytearray(snapshot_payload(flags=0x41))
        payload[2 + 6 + 5] &= ~0x40
        ctl._serial = FakeSerial([write, b"", response(bytes(payload))])
        channels = ctl.set_output_disabled(2, False)
        self.assertEqual(len(channels), 4)
        self.assertEqual([c["output_disabled"] for c in channels], [True, False, True, True])
        self.assertEqual(ctl._serial.writes, [write, p.build_read(1, 0xFE), p.build_read(1, 0xFE)])

    def test_disable_readback_timeout_gets_one_bounded_fresh_read(self):
        ctl = p.SerialController("COM_TEST")
        write = p.build_write(1, 0x102, 1)
        ctl._serial = FakeSerial([write, b"", response(snapshot_payload(flags=0x41))])
        with patch.object(p.time, "sleep") as sleep:
            self.assertTrue(ctl.set_output_disabled(2, True)[1]["output_disabled"])
        self.assertEqual(ctl._serial.writes, [write, p.build_read(1, 0xFE), p.build_read(1, 0xFE)])
        sleep.assert_any_call(.05)

    def test_missing_write_echo_never_replays_enable(self):
        ctl = p.SerialController("COM_TEST")
        write = p.build_write(1, 0x102, 0)
        ctl._serial = FakeSerial([b"", write])
        with self.assertRaises(p.SerialResponseTimeout):
            ctl.set_output_disabled(2, False)
        self.assertEqual(ctl._serial.writes, [write, p.build_read(1, 0xFE)])

    def test_missing_output_echo_applied_is_reconciled_once_for_enable_and_disable(self):
        for disabled in (False, True):
            for stop_requested in (False, True):
                with self.subTest(disabled=disabled, stop_requested=stop_requested):
                    ctl = p.SerialController("COM_TEST")
                    ctl.read_retry_allowed = lambda: not stop_requested
                    write = p.build_write(1, 0x103, int(disabled))
                    payload = bytearray(snapshot_payload(flags=0x41))
                    if not disabled:
                        payload[2 + 6 * 2 + 5] &= ~0x40
                    ctl._serial = FakeSerial([b"", response(bytes(payload))])
                    channels = ctl.set_output_disabled(3, disabled)
                    self.assertEqual([c["output_disabled"] for c in channels],
                                     [True, True, disabled, True])
                    self.assertEqual(ctl._serial.writes, [write, p.build_read(1, 0xFE)])
                    self.assertEqual(ctl._serial.reset_count, 2)

    def test_missing_output_echo_not_applied_preserves_original_timeout(self):
        for disabled in (True,):
            with self.subTest(disabled=disabled):
                ctl = p.SerialController("COM_TEST")
                write = p.build_write(1, 0x103, int(disabled))
                payload = snapshot_payload(flags=1 if disabled else 0x41)
                ctl._serial = FakeSerial([b"", response(payload)])
                with self.assertRaises(p.SerialResponseTimeout) as caught:
                    ctl.set_output_disabled(3, disabled)
                self.assertIn("FC06 register 0x0103", str(caught.exception))
                self.assertIsInstance(caught.exception.__cause__, TimeoutError)
                self.assertIn("did not confirm", " ".join(caught.exception.__notes__))
                self.assertEqual(ctl._serial.writes, [write, p.build_read(1, 0xFE),
                                                     write, p.build_read(1, 0xFE)])

    def test_missing_enable_echo_with_both_pair_members_off_is_typed_deferral(self):
        ctl = p.SerialController("COM_TEST")
        write = p.build_write(1, 0x102, 0)
        ctl._serial = FakeSerial([b"", response(snapshot_payload(flags=0x41))])
        with self.assertRaises(p.SafeEnableDeferred) as caught:
            ctl.set_output_disabled(2, False)
        self.assertEqual(caught.exception.channel, 2)
        self.assertTrue(caught.exception.channels[0]["output_disabled"])
        self.assertTrue(caught.exception.channels[1]["output_disabled"])
        self.assertIsInstance(caught.exception.timeout, p.SerialResponseTimeout)
        self.assertEqual(ctl._serial.writes, [write, p.build_read(1, 0xFE)])

    def test_missing_enable_echo_opposite_on_remains_hard_timeout(self):
        ctl = p.SerialController("COM_TEST")
        write = p.build_write(1, 0x102, 0)
        payload = bytearray(snapshot_payload(flags=0x41))
        payload[2 + 5] &= ~0x40
        ctl._serial = FakeSerial([b"", response(bytes(payload))])
        with self.assertRaises(p.SerialResponseTimeout):
            ctl.set_output_disabled(2, False)
        self.assertEqual(ctl._serial.writes, [write, p.build_read(1, 0xFE)])

    def test_missing_output_echo_failed_reconciliation_preserves_error_without_retry(self):
        good = response(snapshot_payload(flags=0x41))
        for reply in (good[:-1] + bytes([good[-1] ^ 1]),
                      response(snapshot_payload(flags=0x41), addr=2),
                      response(snapshot_payload(flags=0x41), func=4),
                      p.with_crc(b"\x01\x83\x02")):
            with self.subTest(reply=reply):
                ctl = p.SerialController("COM_TEST")
                write = p.build_write(1, 0x103, 1)
                ctl._serial = FakeSerial([b"", reply, good])
                with self.assertRaises(p.SerialResponseTimeout) as caught:
                    ctl.set_output_disabled(3, True)
                self.assertIn("FC06 register 0x0103", str(caught.exception))
                self.assertIsInstance(caught.exception.__cause__, TimeoutError)
                self.assertIn("reconciliation failed", " ".join(caught.exception.__notes__))
                self.assertEqual(ctl._serial.writes, [write, p.build_read(1, 0xFE)])

    def test_double_timeout_one_fresh_read_for_enable_and_disable(self):
        for disabled in (False, True):
            with self.subTest(disabled=disabled):
                ctl = p.SerialController("COM_TEST")
                write = p.build_write(1, 0x103, int(disabled))
                payload = bytearray(snapshot_payload(flags=0x41))
                if not disabled:
                    payload[2 + 6 * 2 + 5] &= ~0x40
                ctl._serial = FakeSerial([b"", b"", response(bytes(payload))])
                with patch.object(p.time, "sleep") as sleep:
                    channels = ctl.set_output_disabled(3, disabled)
                self.assertEqual(channels[2]["output_disabled"], disabled)
                self.assertEqual(ctl._serial.writes, [write, p.build_read(1, 0xFE), p.build_read(1, 0xFE)])
                sleep.assert_any_call(.05)

    def test_double_timeout_retry_failure_preserves_write_timeout(self):
        for disabled in (False, True):
            for reply in (b"", response(snapshot_payload(flags=1 if disabled else 0x41))):
                with self.subTest(disabled=disabled, reply=reply):
                    ctl = p.SerialController("COM_TEST")
                    write = p.build_write(1, 0x103, int(disabled))
                    ctl._serial = FakeSerial([b"", b"", reply, response(snapshot_payload())])
                    expected = p.SerialResponseTimeout if disabled or not reply else p.SafeEnableDeferred
                    with patch.object(p.time, "sleep"), self.assertRaises(expected) as caught:
                        ctl.set_output_disabled(3, disabled)
                    original = caught.exception.timeout if expected is p.SafeEnableDeferred else caught.exception
                    self.assertIn("FC06 register 0x0103", str(original))
                    self.assertIsInstance(original.__cause__, TimeoutError)
                    self.assertIn("reconciliation", " ".join(original.__notes__))
                    requests = [write, p.build_read(1, 0xFE), p.build_read(1, 0xFE)]
                    if disabled and reply:
                        requests.append(write)
                    self.assertEqual(ctl._serial.writes, requests)

    def test_stop_suppresses_extra_read_before_and_after_backoff(self):
        for stop_before in (True, False):
            with self.subTest(stop_before=stop_before):
                ctl = p.SerialController("COM_TEST")
                write = p.build_write(1, 0x103, 0)
                ctl._serial = FakeSerial([b"", b"", response(snapshot_payload())])
                checks = iter([False] if stop_before else [True, False])
                ctl.read_retry_allowed = lambda: next(checks)
                with patch.object(p.time, "sleep"), self.assertRaises(p.SerialResponseTimeout):
                    ctl.set_output_disabled(3, False)
                self.assertEqual(ctl._serial.writes, [write, p.build_read(1, 0xFE)])

    def test_setpoint_checks_precision_then_verifies_readback(self):
        ctl = p.SerialController("COM_TEST")
        ctl._serial = FakeSerial([response(snapshot_payload()), response(parameter_payload())])
        with self.assertRaises(ValueError):
            ctl.set_setpoint(1, 20.55)
        self.assertTrue(all(x[1] == 3 for x in ctl._serial.writes))
        write = p.build_write(1, 7, -215)
        ctl._serial = FakeSerial([response(snapshot_payload()), response(parameter_payload()), write, response(snapshot_payload(sp=-215))])
        ctl.set_setpoint(1, -21.5)
        self.assertEqual([x for x in ctl._serial.writes if x[1] == 6], [write])

    def test_setpoint_nan_limits_and_unconfirmed_output_fail(self):
        ctl = p.SerialController("COM_TEST")
        with self.assertRaises(ValueError):
            ctl.set_setpoint(1, float("nan"))
        ctl._serial = FakeSerial([p.build_write(1, 0x101, 1), response(snapshot_payload(flags=1))])
        with self.assertRaisesRegex(RuntimeError, "not confirmed"):
            ctl.set_output_disabled(1, True)
        ctl._serial = FakeSerial([p.build_write(1, 0x101, 1), response(snapshot_payload(flags=0x41))])
        ctl.set_output_disabled(1, True)

    def test_connect_is_read_only_and_rejects_wrong_model(self):
        ctl = p.SerialController("COM_TEST")
        fake = FakeSerial([response(b"\x00\x68"), response(snapshot_payload()),
                           response(snapshot_payload()), response(parameter_payload()),
                           response(snapshot_payload())])
        with patch.dict("sys.modules", {"serial": SimpleNamespace(Serial=lambda **kwargs: fake)}):
            channels = ctl.connect()
        self.assertEqual(len(channels), 4)
        self.assertEqual(channels[0]["parameters"]["psh"], 999.9)
        self.assertTrue(all(frame[1] == 3 for frame in fake.writes))
        ctl.close()
        wrong = FakeSerial([response(b"\x00\x67")])
        with patch.dict("sys.modules", {"serial": SimpleNamespace(Serial=lambda **kwargs: wrong)}):
            with self.assertRaisesRegex(RuntimeError, "model"):
                ctl.connect()
        self.assertFalse(wrong.is_open)
        self.assertEqual(len(wrong.writes), 1)

    def test_current_parameter_limits_reject_without_any_write(self):
        ctl = p.SerialController("COM_TEST")
        params = bytearray(parameter_payload())
        struct.pack_into(">h", params, 2 + 17 * 2, 500)  # current CH1 PSH=50.0
        ctl._serial = FakeSerial([response(snapshot_payload()), response(bytes(params))])
        with self.assertRaisesRegex(ValueError, "PSL/PSH"):
            ctl.set_setpoint(1, 60)
        self.assertTrue(all(frame[1] == 3 for frame in ctl._serial.writes))

    def test_hysteresis_whitelist_scaling_and_full_parameter_readback(self):
        for channel, register in enumerate((14, 28, 42, 56), 1):
            with self.subTest(channel=channel):
                ctl = p.SerialController("COM_TEST")
                before = parameters_with({r: 20 for r in p.HY_REGISTERS})
                after = parameters_with({r: 1 if r == register else 20 for r in p.HY_REGISTERS})
                write = p.build_write(1, register, 1)
                ctl._serial = FakeSerial([response(snapshot_payload(flags=0x41)), response(before),
                                         write, response(snapshot_payload(flags=0x41)), response(after)])
                parameters = ctl.set_hysteresis(channel, .1)
                self.assertEqual(parameters[channel - 1]["hy"], .1)
                self.assertEqual([x for x in ctl._serial.writes if x[1] == 6], [write])
                self.assertEqual(ctl._serial.writes,
                                 [p.build_read(1, 0xFE), p.build_read(1, 0xFD), write,
                                  p.build_read(1, 0xFE), p.build_read(1, 0xFD)])
                parameters[channel - 1]["hy"] = 9  # Do not expose cached mutable state.
                self.assertEqual(ctl._parameters[channel - 1]["hy"], .1)
        for register in p.HY_REGISTERS:
            for raw in (0, -1, 1001, True, 1.5):
                with self.subTest(register=register, raw=raw), self.assertRaises(ValueError):
                    p.build_write(1, register, raw)
            self.assertEqual(p.build_write(1, register, 1000)[4:6], b"\x03\xe8")

    def test_hysteresis_invalid_numbers_precision_and_range_never_write(self):
        for value in (True, None, [], "bad", float("nan"), float("inf"), float("-inf")):
            ctl = p.SerialController("COM_TEST")
            with self.subTest(value=value), self.assertRaises(ValueError):
                ctl.set_hysteresis(2, value)
            self.assertIsNone(ctl._serial)
        for value in (0, -.1, 100.1, .15):
            ctl = p.SerialController("COM_TEST")
            ctl._serial = FakeSerial([response(snapshot_payload(flags=0x41)), response(parameter_payload())])
            with self.subTest(value=value), self.assertRaises(ValueError):
                ctl.set_hysteresis(2, value)
            self.assertTrue(all(x[1] == 3 for x in ctl._serial.writes))

    def test_hysteresis_requires_both_pair_members_disabled_but_not_other_pair(self):
        for enabled_index in (0, 1):
            data = bytearray(snapshot_payload(flags=0x41))
            data[2 + 6 * enabled_index + 5] &= ~0x40
            ctl = p.SerialController("COM_TEST")
            ctl._serial = FakeSerial([response(bytes(data)), response(parameter_payload())])
            with self.subTest(enabled=enabled_index), self.assertRaisesRegex(ValueError, "Both pair outputs"):
                ctl.set_hysteresis(2, .1)
            self.assertTrue(all(x[1] == 3 for x in ctl._serial.writes))
        data = bytearray(snapshot_payload(flags=0x41))
        data[2 + 6 * 3 + 5] &= ~0x40
        ctl = p.SerialController("COM_TEST")
        write = p.build_write(1, 28, 1)
        ctl._serial = FakeSerial([response(bytes(data)), response(parameter_payload()), write,
                                 response(bytes(data)), response(parameters_with({28: 1}))])
        self.assertEqual(ctl.set_hysteresis(2, .1)[1]["hy"], .1)

    def test_hysteresis_identical_value_is_read_only(self):
        ctl = p.SerialController("COM_TEST")
        ctl._serial = FakeSerial([response(snapshot_payload(flags=0x41)), response(parameters_with({28: 1}))])
        self.assertEqual(ctl.set_hysteresis(2, .1)[1]["hy"], .1)
        self.assertTrue(all(x[1] == 3 for x in ctl._serial.writes))

    def test_hysteresis_bad_readback_and_unrelated_mutation_are_rejected(self):
        cases = ((parameters_with({28: 2}), "HY readback"),
                 (parameters_with({28: 1, 24: 1}), "unrelated"),  # Selected channel P.
                 (parameters_with({28: 1, 14: 1}), "unrelated"),  # Other channel HY.
                 (parameters_with({28: 1, 0: 1}), "unrelated"),  # Shared privilege.
                 (parameters_with({28: 1, 49: 401}), "unrelated"))  # Other channel SP.
        for after, message in cases:
            with self.subTest(message=message, data=after):
                ctl = p.SerialController("COM_TEST")
                write = p.build_write(1, 28, 1)
                ctl._serial = FakeSerial([response(snapshot_payload(flags=0x41)), response(parameter_payload()), write,
                                         response(snapshot_payload(flags=0x41)), response(after)])
                with self.assertRaisesRegex(RuntimeError, message):
                    ctl.set_hysteresis(2, .1)
                self.assertEqual([x for x in ctl._serial.writes if x[1] == 6], [write])

    def test_hysteresis_precision_or_disable_change_during_verification_is_rejected(self):
        for flags, message in ((0x42, "Decimal precision"), (0x01, "disable readback")):
            ctl = p.SerialController("COM_TEST")
            write = p.build_write(1, 28, 1)
            ctl._serial = FakeSerial([response(snapshot_payload(flags=0x41)), response(parameter_payload()), write,
                                     response(snapshot_payload(flags=flags)), response(parameters_with({28: 1}))])
            with self.subTest(flags=flags), self.assertRaisesRegex(RuntimeError, message):
                ctl.set_hysteresis(2, .1)
            self.assertEqual([x for x in ctl._serial.writes if x[1] == 6], [write])

    def test_hysteresis_write_echo_failure_is_not_replayed(self):
        ctl = p.SerialController("COM_TEST")
        write = p.build_write(1, 28, 1)
        ctl._serial = FakeSerial([response(snapshot_payload(flags=0x41)), response(parameter_payload()), b"", write])
        with self.assertRaises(p.SerialResponseTimeout):
            ctl.set_hysteresis(2, .1)
        self.assertEqual([x for x in ctl._serial.writes if x[1] == 6], [write])


if __name__ == "__main__":
    unittest.main()
