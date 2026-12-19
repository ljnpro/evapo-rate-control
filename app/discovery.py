"""Read-only KCM discovery. USB location/COM number is never an identity."""
from __future__ import annotations


class DiscoveryError(RuntimeError):
    pass


def usb_ports():
    from serial.tools import list_ports
    result = []
    for port in list_ports.comports():
        # Exclude motherboard/Bluetooth COM ports. Some Windows drivers omit
        # vid/pid but still provide the USB marker in the hardware identifier.
        hwid = str(getattr(port, "hwid", "")).upper()
        if getattr(port, "vid", None) is None and "USB" not in hwid:
            continue
        result.append(port)
    return sorted(result, key=lambda port: port.device.upper())


def discover_controller(factory, baudrate=9600, address=1, *, ports=None, preferred=None):
    """Return the sole verified connected device, its port, and live channels.

    factory.connect() validates KCM model 104 and protocol frames without any
    setting writes. Every candidate is checked before selecting; even a matching
    CH340 VID/PID or USB serial number alone cannot authorize a shutdown write.
    The selected serial handle stays open to avoid a probe/connect race.
    """
    ports = list(usb_ports() if ports is None else ports)
    ports.sort(key=lambda p: (p.device.upper() != str(preferred).upper(), p.device.upper()))
    matches, failures = [], []
    try:
        for port in ports:
            device = None
            try:
                device = factory(port.device, baudrate=baudrate, address=address)
                channels = device.connect()
                matches.append((device, port, channels))
            except Exception as exc:
                if device is not None:
                    device.close()
                failures.append(f"{port.device}: {exc}")
        if not matches:
            detail = "; ".join(failures)
            raise DiscoveryError("KCM controller not found. Connect the USB adapter; automatic detection will retry."
                                 + (f" {detail}" if detail else ""))
        if len(matches) != 1:
            raise DiscoveryError("Multiple KCM controllers found (" + ", ".join(p.device for _, p, _ in matches)
                                 + "). Select a COM port in Settings.")
        return matches.pop()
    finally:
        for device, _, _ in matches:
            device.close()
