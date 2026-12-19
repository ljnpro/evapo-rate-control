"""USB discovery/replug tests use fakes exclusively; never open a real port."""
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from discovery import DiscoveryError, discover_controller, usb_ports
from server import Dashboard, SimulationController
from protocol import SerialTransactionError


def port(name, vid=0x1A86, hwid="USB VID:PID=1A86:7523"):
    return SimpleNamespace(device=name, vid=vid, pid=0x7523, serial_number="", hwid=hwid)


class FakeKCM(SimulationController):
    def __init__(self, name, events, *, wrong_model=False):
        super().__init__()
        self.name, self.events, self.wrong_model = name, events, wrong_model
        self.disabled = [False] * 4
        self.closed = 0

    def connect(self):
        self.events.append((self.name, "probe"))
        if self.wrong_model:
            raise RuntimeError("Device model does not match")
        return self.read_snapshot()

    def close(self):
        self.closed += 1

    def set_output_disabled(self, channel, disabled):
        self.events.append((self.name, "output", channel, disabled))
        super().set_output_disabled(channel, disabled)

    def set_setpoint(self, channel, value):
        raise AssertionError("Discovery must never write setpoints")


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.events = []
        self.devices = {}
        self.app = Dashboard(self.temp.name, factory=lambda name, **kw: self.devices[name])

    def tearDown(self):
        self.app.close()
        self.temp.cleanup()

    def test_usb_candidates_exclude_bluetooth_and_motherboard(self):
        available = [port("COM3"), port("COM4", None, "USB\\VID_1234"),
                     port("COM5", None, "BTHENUM"), port("COM1", None, "ACPI\\PNP0501")]
        with patch("serial.tools.list_ports.comports", return_value=available):
            self.assertEqual([p.device for p in usb_ports()], ["COM3", "COM4"])

    def test_new_com_probes_all_before_any_four_off_writes(self):
        self.devices = {"COM3": FakeKCM("COM3", self.events, wrong_model=True),
                        "COM12": FakeKCM("COM12", self.events)}
        with patch("server.usb_ports", return_value=[port("COM3"), port("COM12")]):
            state = self.app.connect_and_stop({"port": "AUTO"})
        self.assertEqual(self.events[:2], [("COM3", "probe"), ("COM12", "probe")])
        self.assertEqual(self.events[2:], [("COM12", "output", i, True) for i in range(1, 5)])
        self.assertEqual(self.devices["COM3"].closed, 1)
        self.assertEqual(state["port"], "COM12")
        self.assertEqual(state["port_selection"], "auto")
        self.assertTrue(state["safety"]["stop_confirmed"])
        self.assertFalse(state["recording"])
        self.assertFalse(state["control_running"])

    def test_two_valid_controllers_never_receive_a_write(self):
        self.devices = {p: FakeKCM(p, self.events) for p in ("COM3", "COM12")}
        with patch("server.usb_ports", return_value=[port("COM3"), port("COM12")]):
            with self.assertRaisesRegex(DiscoveryError, "Multiple KCM"):
                self.app.connect_and_stop({"port": "AUTO"})
        self.assertEqual(self.events, [("COM3", "probe"), ("COM12", "probe")])
        self.assertTrue(all(d.closed == 1 for d in self.devices.values()))
        self.assertFalse(self.app.connected)
        self.assertFalse(self.app.stop_confirmed)

    def test_no_usb_does_not_try_fixed_com_or_simulation(self):
        with patch("server.usb_ports", return_value=[]):
            with self.assertRaisesRegex(DiscoveryError, "not found"):
                self.app.connect_and_stop({"port": "AUTO"})
        self.assertEqual(self.events, [])
        self.assertEqual(self.app.mode, "serial")
        self.assertTrue(self.app.connection_lost)
        self.assertIsNone(self.app.controller)

    def test_missing_at_start_can_connect_on_later_attempt(self):
        with patch("server.usb_ports", return_value=[]):
            with self.assertRaises(DiscoveryError):
                self.app.connect_and_stop({"port": "AUTO"})
        self.devices["COM19"] = FakeKCM("COM19", self.events)
        with patch("server.usb_ports", return_value=[port("COM19")]):
            state = self.app.connect_and_stop({"port": "AUTO"})
        self.assertTrue(state["connected"])
        self.assertFalse(state["connection_lost"])
        self.assertTrue(state["safety"]["readback_verified"])

    def test_unconfirmed_old_port_vanished_rebind_preserves_lock_and_cooldown(self):
        old = FakeKCM("COM3", self.events)
        new = FakeKCM("COM12", self.events)
        new.disabled = [True] * 4
        self.app.mode, self.app.controller, self.app.port = "serial", old, "COM3"
        self.app._bind_interlock_device()
        self.app._accept(old.read_snapshot())
        self.app.control_owned = True
        self.app.emergency.set()
        self.devices["COM12"] = new
        with patch("server.usb_ports", return_value=[port("COM12")]):
            state = self.app.connect_and_stop({"port": "AUTO"})
        self.assertEqual(state["port"], "COM12")
        self.assertTrue(state["safety"]["emergency_latched"])
        self.assertFalse(state["recording"])
        self.assertFalse(state["control_running"])
        self.assertGreater(self.app.supervisor.cooldowns()["temperature"], 4)
        self.assertEqual(self.events[1:], [("COM12", "output", i, True) for i in range(1, 5)])

    def test_unconfirmed_old_port_still_present_cannot_abandon_it(self):
        old = FakeKCM("COM3", self.events, wrong_model=True)
        new = FakeKCM("COM12", self.events)
        self.app.mode, self.app.controller, self.app.port = "serial", old, "COM3"
        self.app.control_owned = True
        self.app.emergency.set()
        self.devices = {"COM3": old, "COM12": new}
        with patch("server.usb_ports", return_value=[port("COM3"), port("COM12")]):
            with self.assertRaisesRegex(ValueError, "previous controller"):
                self.app.connect_and_stop({"port": "AUTO"})
        self.assertTrue(self.app.control_owned)
        self.assertTrue(self.app.emergency.is_set())
        self.assertFalse(any(event[1] == "output" for event in self.events))

    def test_saved_interval_carries_over_com_renumber_without_extending_expired(self):
        self.devices["COM12"] = FakeKCM("COM12", self.events)
        self.devices["COM12"].disabled = [True] * 4
        self.app.cooldown_records["serial:COM3:1"] = {"temperature": 1004, "humidity": 999}
        with patch("server.usb_ports", return_value=[port("COM12")]), patch("server.time.time", return_value=1000):
            self.app.connect_and_stop({"port": "AUTO"})
        remaining = self.app.supervisor.cooldowns()
        self.assertGreater(remaining["temperature"], 3)
        self.assertEqual(remaining["humidity"], 0)

    def test_wrapped_transport_fault_requests_recovery(self):
        def fail():
            try:
                raise SerialTransactionError("USB removed")
            except SerialTransactionError as exc:
                raise RuntimeError("Interlock read failed") from exc
        with patch.object(self.app.controller, "read_snapshot", side_effect=fail):
            self.app.poll_once()
        self.assertTrue(self.app.connection_lost)
        self.assertFalse(self.app.readback_verified)

    def test_disk_error_does_not_trigger_usb_rediscovery(self):
        with patch.object(self.app, "_sample", side_effect=OSError("disk full")):
            self.app.poll_once()
        self.assertFalse(self.app.connection_lost)


if __name__ == "__main__":
    unittest.main()
