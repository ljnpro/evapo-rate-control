"""Exercise the shipped Qt bridge and its real timer with simulated USB hardware.

Usage: Qt-enabled Python field_probe.py PATH_TO_SOURCE OUTPUT_JSON.
No physical port is enumerated or opened; all serial endpoints are injected.
"""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
source = Path(sys.argv[1]).resolve()
sys.path[:0] = [str(source / "app"), str(source / "app/vendor")]
from PySide6.QtWidgets import QApplication
from native import Backend
from protocol import SerialTransactionError
from server import Dashboard, SimulationController

qt = QApplication.instance() or QApplication([])


def wait_for(predicate, limit=7):
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        qt.processEvents()
        if predicate():
            return
        time.sleep(.01)
    raise TimeoutError("Timed out while waiting for the simulated USB state")


class Peer(SimulationController):
    def __init__(self, bus, name, baudrate, address):
        super().__init__()
        self.bus, self.name = bus, name
        self.baudrate, self.address = baudrate, address

    def connect(self):
        self.bus.probes.append([self.name, self.baudrate, self.address])
        if self.bus.online.get(self.name) != (self.baudrate, self.address):
            raise SerialTransactionError("No compatible peer at this port and address")
        return self.read_snapshot()

    def read_snapshot(self):
        if self.name not in self.bus.online:
            raise SerialTransactionError("Test adapter unplugged")
        return super().read_snapshot()

    def set_output_disabled(self, channel, disabled):
        if self.name not in self.bus.online:
            raise SerialTransactionError("Test adapter unplugged")
        self.bus.writes.append([self.name, channel, disabled])
        super().set_output_disabled(channel, disabled)


class Bus:
    def __init__(self):
        self.online = {}
        self.probes, self.writes = [], []
        self.scans = 0
    def ports(self):
        self.scans += 1
        return [SimpleNamespace(device=name, vid=0x1a86, pid=0x7523) for name in self.online]
    def open(self, name, baudrate, address):
        return Peer(self, name, baudrate, address)


def exercise():
    result = {}
    bus = Bus()
    with tempfile.TemporaryDirectory() as folder, patch("server.usb_ports", side_effect=bus.ports):
        dashboard = Dashboard(Path(folder) / "runs", factory=bus.open)
        bridge = Backend(dashboard, auto_connect=True)
        try:
            wait_for(lambda: bus.scans and not bridge.busy)
            assert not dashboard.connected and dashboard.mode == "serial" and not bus.writes
            result["retry_interval_ms"] = bridge._reconnect_timer.interval()
            bus.online["COM29"] = (9600, 1)
            wait_for(lambda: dashboard.connected and not bridge.busy)
            assert dashboard.port == "COM29" and dashboard.stop_confirmed and not dashboard.recording
            assert bus.writes == [["COM29", i, True] for i in range(1, 5)]
            result["late_insertion"] = dict(port=dashboard.port, four_disables=True)
            del bus.online["COM29"]
            wait_for(lambda: dashboard.connection_lost)
            assert dashboard.emergency.is_set()
            bus.online["COM41"] = (9600, 1)
            wait_for(lambda: dashboard.port == "COM41" and dashboard.connected and not bridge.busy)
            assert dashboard.emergency.is_set() and dashboard.stop_confirmed
            assert not dashboard.recording and not any(not item[2] for item in bus.writes)
            result["unplug_renumber"] = dict(port=dashboard.port, latched=True, restarted=False)
        finally:
            dashboard.close()
            bridge.dispose()

    bus = Bus()
    with tempfile.TemporaryDirectory() as folder, patch("server.usb_ports", side_effect=bus.ports):
        dashboard = Dashboard(Path(folder) / "runs", factory=bus.open)
        bridge = Backend(dashboard, auto_connect=True)
        try:
            wait_for(lambda: bus.scans and not bridge.busy)
            # Simulate an operator choosing custom serial settings while the
            # chamber's adapter has not yet appeared in Windows Device Manager.
            initial_scans = bus.scans
            bridge.connectDevice("serial", "AUTO", 19200, 7)
            wait_for(lambda: bus.scans > initial_scans and not bridge.busy)
            bus.online["COM51"] = (19200, 7)
            wait_for(lambda: len(bus.probes) >= 1 and not bridge.busy)
            result["custom_after_missing"] = dict(requested=[19200, 7], most_recent_probe=bus.probes[-1],
                                                  connected=dashboard.connected, writes=bus.writes)
        finally:
            dashboard.close()
            bridge.dispose()
    bus = Bus()
    bus.online["COM8"] = (9600, 1)
    with tempfile.TemporaryDirectory() as folder, patch("server.usb_ports", side_effect=bus.ports):
        dashboard = Dashboard(Path(folder) / "runs", factory=bus.open)
        bridge = Backend(dashboard, auto_connect=True)
        try:
            wait_for(lambda: dashboard.connected and not bridge.busy)
            bridge.startControlRun("26", "45", "hold", "software")
            wait_for(lambda: dashboard.recording and not bridge.busy)
            before_runs = len(dashboard.state()["runs"])
            del bus.online["COM8"]
            wait_for(lambda: dashboard.connection_lost and not dashboard.recording)
            assert dashboard.emergency.is_set()
            bus.writes.clear()
            bus.online["COM23"] = (9600, 1)
            wait_for(lambda: dashboard.port == "COM23" and dashboard.stop_confirmed and not bridge.busy)
            assert dashboard.emergency.is_set() and not dashboard.recording
            assert len(dashboard.state()["runs"]) == before_runs
            assert bus.writes and all(event[2] is True for event in bus.writes)
            result["mid_run_replug"] = dict(port=dashboard.port, previous_run_stopped=True,
                                            latched=True, new_run_created=False, disable_only=True)
        finally:
            dashboard.close()
            bridge.dispose()
    return result


if __name__ == "__main__":
    report = exercise()
    out = Path(sys.argv[2])
    out.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
