"""Exercise the actual serial protocol over isolated POSIX pseudo-terminals.

Two private, in-memory terminal endpoints stand in for cable-connected lab
equipment. Serial discovery receives only those explicit paths via injection.
"""
from contextlib import ExitStack
import json
from pathlib import Path
import os
import pty
import select
import struct
import sys
import tempfile
import threading
import tty
from types import SimpleNamespace
from unittest.mock import patch

source = Path(sys.argv[1]).resolve()
sys.path[:0] = [str(source / "app"), str(source / "tests")]
from discovery import DiscoveryError
from protocol import SerialController, with_crc
from server import Dashboard
from test_protocol import parameter_payload, response


class WireDevice:
    def __init__(self, model=104):
        self.model = model
        self.address = 7
        self.disabled = [False] * 4
        self.master, self.slave = pty.openpty()
        tty.setraw(self.slave)
        self.path = os.ttyname(self.slave)
        self.requests = []
        self.done = threading.Event()
        self.thread = threading.Thread(target=self.process, daemon=True)
        self.thread.start()

    def close(self):
        self.done.set()
        self.thread.join(1)
        os.close(self.master)
        os.close(self.slave)

    def process(self):
        received = bytearray()
        while not self.done.is_set():
            if not select.select([self.master], [], [], .02)[0]:
                continue
            received.extend(os.read(self.master, 2048))
            while len(received) >= 8:
                request = bytes(received[:8])
                del received[:8]
                assert request == with_crc(request[:6])
                addr, func, register, value = struct.unpack(">BBHH", request[:6])
                self.requests.append([addr, func, register, value])
                if addr != self.address:
                    continue
                if func == 6:
                    assert 0x101 <= register <= 0x104 and value == 1
                    self.disabled[register - 0x101] = True
                    answer = request
                else:
                    assert func == 3
                    if register == 0xFF:
                        payload = bytes([0, self.model])
                    elif register == 0xFD:
                        payload = parameter_payload()
                    else:
                        assert register == 0xFE
                        channels = [struct.pack(">hhBB", 220 if i < 2 else 450, 300, 0, 1 | (0x40 if flag else 0))
                                    for i, flag in enumerate(self.disabled)]
                        payload = bytes([0, self.model]) + b"".join(channels)
                    answer = response(payload, addr=addr)
                os.write(self.master, answer)


def main():
    with ExitStack() as stack:
        virtual = {"COM16": WireDevice(103), "COM21": WireDevice()}
        for peer in virtual.values():
            stack.callback(peer.close)
        ports = [SimpleNamespace(device=name) for name in virtual]
        def serial(name, baudrate, address):
            return SerialController(virtual[name].path, baudrate=baudrate, address=address)
        path = stack.enter_context(tempfile.TemporaryDirectory())
        app = Dashboard(path, factory=serial)
        stack.callback(app.close)
        stack.enter_context(patch("server.usb_ports", return_value=ports))
        data = {"port":"AUTO", "baudrate":19200, "address":7}
        discovered = app.connect_and_stop(data)
        assert discovered["port"] == "COM21" and discovered["safety"]["stop_confirmed"]
        assert virtual["COM16"].requests == [[7,3,255,1]]
        writes = [r for r in virtual["COM21"].requests if r[1] != 3]
        assert writes == [[7,6,0x101+i,1] for i in range(4)]
        assert all(virtual["COM21"].disabled)
        # Now attach a second valid model: both are probed and neither is written.
        virtual["COM16"].model = 104
        for peer in virtual.values():
            peer.requests.clear()
        try:
            app.connect_and_stop(data)
        except DiscoveryError as exc:
            assert "Multiple KCM controllers found" in str(exc)
        else:
            raise AssertionError("Two matching controllers were silently accepted")
        assert all(all(r[1] == 3 for r in peer.requests) for peer in virtual.values())
        receipt = {"physical_device_access":False, "transport":"pySerial on two allocated POSIX PTYs",
                   "selected":"COM21", "baud":19200, "address":7, "wrong_model_writes":0,
                   "selected_disable_registers":[hex(r[2]) for r in writes],
                   "all_four_confirmed_off":True, "ambiguous_model_writes":0}
        print(json.dumps(receipt, indent=2))


if __name__ == "__main__":
    main()
