"""Regression coverage for Auto settings during USB enumeration failures."""
import tempfile
import unittest
from unittest.mock import patch

from discovery import DiscoveryError
from server import Dashboard


class DiscoveryLinkSettingsTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.app = Dashboard(self.folder.name)
        self.addCleanup(self.app.close)

    def test_absent_adapter_retains_valid_new_settings(self):
        with patch("server.usb_ports", return_value=[]):
            with self.assertRaises(DiscoveryError):
                self.app.connect_and_stop({"port": "AUTO", "baudrate": 19200, "address": 7})
        state = self.app.state()
        self.assertEqual((state["baudrate"], state["address"]), (19200, 7))
        self.assertFalse(state["connected"])

    def test_invalid_parameters_do_not_replace_retry_settings(self):
        with patch("server.usb_ports", return_value=[]) as enumerate_ports:
            for baudrate, address in ((19201, 7), (19200, 0)):
                with self.assertRaisesRegex(ValueError, "Invalid baud rate or device address"):
                    self.app.connect_and_stop({"port": "AUTO", "baudrate": baudrate, "address": address})
            enumerate_ports.assert_not_called()
        self.assertEqual((self.app.baudrate, self.app.address), (9600, 1))

    def test_unconfirmed_device_keeps_its_previously_known_link(self):
        self.app.mode = "serial"
        self.app.control_owned = True
        self.app.emergency.set()
        with patch("server.usb_ports", return_value=[]) as enumerate_ports:
            with self.assertRaisesRegex(ValueError, "Stop the previous controller"):
                self.app.connect_and_stop({"port": "AUTO", "baudrate": 19200, "address": 7})
            enumerate_ports.assert_not_called()
            with self.assertRaises(DiscoveryError):
                self.app.connect_and_stop({"port": "AUTO", "baudrate": 19200, "address": 1})
        self.assertEqual((self.app.baudrate, self.app.address), (9600, 1))
        self.assertTrue(self.app.emergency.is_set())


if __name__ == "__main__":
    unittest.main()
