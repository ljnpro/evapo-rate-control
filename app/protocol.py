"""KCM-XJ4M protocol reconstructed from KingCreate 8.0.9.9 (static evidence).

No serial port is opened on import or construction. Firmware behavior has not
been verified against the connected controller. See analysis/protocol.md.
Only SP, HY and the original program's output-disable command can be written.
HY changes require a disabled pair and complete parameter preservation checks.
"""
from __future__ import annotations

import copy
from collections import deque
import logging
import struct
import threading
import time
from decimal import Decimal, InvalidOperation


MODEL_ID = 104
SP_REGISTERS = (7, 21, 35, 49)
HY_REGISTERS = (14, 28, 42, 56)
OUTPUT_REGISTERS = (0x101, 0x102, 0x103, 0x104)
READ_REGISTERS = (0xFD, 0xFE, 0xFF)
SCALED_PARAMETERS = {"sp", "al", "sc", "p", "hy", "psh", "psl"}
CHANNEL_PARAMETERS = ("alp", "sp", "al", "sc", "p", "i", "d", "at", "hy", "cool", "dp", "psh", "psl")


class SerialTransactionError(RuntimeError):
    """A failed transaction with its original cause and bounded frame evidence."""


class SerialResponseTimeout(SerialTransactionError):
    """No complete response arrived; only a pure read may be retried once."""


class ProfileReadCancelled(RuntimeError):
    """A native provenance read was superseded; never an output result."""


class SafeEnableDeferred(Exception):
    """A lost enable echo was followed by a validated, disabled pair."""

    def __init__(self, channel, channels, timeout):
        super().__init__(f"CH{channel} enable was not confirmed; retry deferred.")
        self.channel = channel
        self.channels = channels
        self.timeout = timeout


def crc16(data: bytes) -> int:
    """CRC-16/MODBUS: init FFFF, reflected polynomial A001."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0xA001 if crc & 1 else 0)
    return crc


def with_crc(data: bytes) -> bytes:
    return data + struct.pack("<H", crc16(data))


def _address(address: int) -> int:
    if isinstance(address, bool) or not isinstance(address, int) or not 1 <= address <= 247:
        raise ValueError("Device address must be 1–247; broadcast is disabled.")
    return address


def _channel(channel: int) -> int:
    if isinstance(channel, bool) or not isinstance(channel, int) or not 1 <= channel <= 4:
        raise ValueError("Channel must be 1–4.")
    return channel - 1


def build_read(address: int, register: int) -> bytes:
    if register not in READ_REGISTERS:
        raise ValueError("Only verified model, live-data and parameter reads are supported.")
    return with_crc(struct.pack(">BBHH", _address(address), 3, register, 1))


def build_write(address: int, register: int, value: int) -> bytes:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("The raw register value must be an integer.")
    if register in SP_REGISTERS:
        if not -1999 <= value <= 9999:
            raise ValueError("Raw SP is outside the original driver range of -1999–9999.")
    elif register in HY_REGISTERS:
        # KCCommun.db model 104 metadata: HY raw range 1–1000, scaled by dP.
        if not 1 <= value <= 1000:
            raise ValueError("Raw HY is outside the original driver range of 1–1000.")
    elif register in OUTPUT_REGISTERS:
        if value not in (0, 1):
            raise ValueError("Output command must be 0 (automatic) or 1 (disabled).")
    else:
        raise ValueError("Only SP, HY and output-disable registers may be written.")
    return with_crc(struct.pack(">BBHH", _address(address), 6, register, value & 0xFFFF))


def validate_response(frame: bytes, address: int, function: int, request: bytes | None = None) -> bytes:
    """Validate the entire response; return read payload or full write echo."""
    if len(frame) < 5:
        raise RuntimeError("Controller response is truncated.")
    if crc16(frame[:-2]) != int.from_bytes(frame[-2:], "little"):
        raise RuntimeError("Controller response failed CRC validation.")
    if frame[0] != address:
        raise RuntimeError("Controller response address does not match.")
    if frame[1] == (function | 0x80):
        if len(frame) != 5:
            raise RuntimeError("Invalid Modbus exception response length.")
        raise RuntimeError(f"Controller returned Modbus exception code {frame[2]}.")
    if frame[1] != function:
        raise RuntimeError("Controller response function does not match.")
    if function == 3:
        if frame[2] == 0 or len(frame) != frame[2] + 5:
            raise RuntimeError("Invalid controller response length.")
        return frame[3:-2]
    if function == 6:
        if request is None or len(frame) != 8 or frame != request:
            raise RuntimeError("Write echo does not match; the setting is unconfirmed.")
        return frame
    raise ValueError("Unsupported function code.")


def parse_snapshot(payload: bytes) -> list[dict]:
    # KingCreate skips two vendor bytes before four 6-byte channel records.
    if len(payload) != 26:
        raise RuntimeError(f"KCM-XJ4M live data must contain 26 bytes; received {len(payload)}.")
    channels = []
    for i in range(4):
        pv_raw, sp_raw, output, flags = struct.unpack_from(">hhBB", payload, 2 + i * 6)
        decimals = 1 if flags & 8 else flags & 3
        scale = 10 ** decimals
        sensor_error = "HH" if pv_raw == 32767 else "LL" if pv_raw == 32512 else None
        channels.append({
            "id": i + 1,
            "pv": None if sensor_error else pv_raw / scale,
            "sp": sp_raw / scale,
            "output": output,
            "output_disabled": bool(flags & 0x40),
            "alarm_disabled": bool(flags & 0x80),
            "alarm": (flags >> 4) & 3,
            "decimals": decimals,
            "sensor_error": sensor_error,
            "pv_raw": pv_raw,
            "sp_raw": sp_raw,
            "flags": flags,
            "parameters": {},
        })
    return channels


def parse_parameters(payload: bytes, decimals: list[int]) -> list[dict]:
    if len(payload) < 124 or (len(payload) - 2) % 2:
        raise RuntimeError("KCM-XJ4M parameter frame is incomplete or has an invalid word length.")
    if len(decimals) != 4 or any(x not in range(4) for x in decimals):
        raise ValueError("Valid decimal precision is required for all four channels.")
    def raw(register: int) -> int:
        return struct.unpack_from(">h", payload, 2 + register * 2)[0]
    result = []
    for i in range(4):
        p = {"config_privilege": raw(0), "cycle_time": raw(1)}
        for offset, name in enumerate(CHANNEL_PARAMETERS):
            value = raw(6 + 14 * i + offset)
            p[name] = value / (10 ** decimals[i]) if name in SCALED_PARAMETERS else value
        result.append(p)
    return result


class SerialController:
    """Explicit connection and a transaction lock; no background hardware I/O."""
    def __init__(self, port: str, baudrate: int = 9600, address: int = 1):
        if not isinstance(port, str) or not port.strip():
            raise ValueError("Select a serial port.")
        if isinstance(baudrate, bool) or not isinstance(baudrate, int) or baudrate <= 0:
            raise ValueError("Baud rate must be a positive integer.")
        self.port = port
        self.baudrate = baudrate
        self.address = _address(address)
        self.timeout = 0.4
        self._serial = None
        self._lock = threading.RLock()
        self._parameters: list[dict] = []
        self._channels: list[dict] = []
        self._last_exchange = 0.0
        self.read_retry_allowed = lambda: True
        # Bounded diagnostic history survives a successful reconciliation. A
        # timeout remains unconfirmed until a fresh complete FE proves it.
        self._output_recovery_history = deque(maxlen=32)

    @property
    def output_recovery_history(self) -> list[dict]:
        with self._lock:
            return copy.deepcopy(list(self._output_recovery_history))

    @staticmethod
    def _confirm_output_recovery(recovery: dict, status: str) -> None:
        recovery["status"] = status
        logging.getLogger(__name__).info(
            "Output recovery confirmed: channel=%s disabled=%s status=%s off_reassertions=%s original_error=%s",
            recovery["channel"], recovery["disabled"], status,
            recovery["off_reassertions"], recovery["error"],
        )

    def connect(self) -> list[dict]:
        with self._lock:
            if self._serial is not None:
                raise RuntimeError("Controller is already connected.")
            try:
                import serial
            except ImportError as exc:
                raise RuntimeError("The pyserial dependency is missing.") from exc
            device = serial.Serial(port=None, baudrate=self.baudrate, bytesize=8,
                                   parity="N", stopbits=1, timeout=self.timeout,
                                   write_timeout=self.timeout, xonxoff=False,
                                   rtscts=False, dsrdtr=False)
            device.dtr = False
            device.rts = False
            device.port = self.port
            self._serial = device
            try:
                device.open()
                model = self._read(0xFF)
                if len(model) < 2 or model[1] != MODEL_ID:
                    raise RuntimeError("Device model does not match; only KCM-XJ4M (model 104) is supported.")
                self.read_snapshot()
                self.read_parameters()
                return self.read_snapshot()
            except Exception:
                self.close()
                raise

    def close(self) -> None:
        with self._lock:
            device, self._serial = self._serial, None
            self._channels = []
            self._parameters = []
            if device is not None:
                device.close()

    def _exchange(self, request: bytes) -> bytes:
        with self._lock:
            device = self._serial
            if device is None or not device.is_open:
                raise RuntimeError("Controller is not connected.")
            # Discard stale/partial previous frames and observe RTU silence.
            time.sleep(max(0.0, 0.005 - (time.monotonic() - self._last_exchange)))
            received = bytearray()
            expected = 3
            started = time.monotonic()
            try:
                device.reset_input_buffer()
                count = device.write(request)
                if count != len(request):
                    raise RuntimeError("Serial request was not fully sent; the result is unconfirmed.")
                device.flush()
                deadline = time.monotonic() + self.timeout
                def exact(size: int) -> bytes:
                    data = bytearray()
                    while len(data) < size:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError("Controller response timed out or was truncated; the result is unconfirmed.")
                        device.timeout = remaining
                        part = device.read(size - len(data))
                        if not part:
                            raise TimeoutError("Controller response timed out or was truncated; the result is unconfirmed.")
                        data.extend(part)
                        received.extend(part)
                    return bytes(data)
                header = exact(3)
                if header[1] & 0x80:
                    expected = 5
                    frame = header + exact(2)
                elif request[1] == 6:
                    expected = 8
                    frame = header + exact(5)
                else:
                    if not 1 <= header[2] <= 250:
                        raise RuntimeError("Invalid controller response byte count.")
                    expected = header[2] + 5
                    frame = header + exact(header[2] + 2)
                return validate_response(frame, self.address, request[1], request)
            except Exception as exc:
                register = int.from_bytes(request[2:4], "big")
                detail = (f"{self.port} address {self.address} FC{request[1]:02X} register 0x{register:04X}: "
                          f"{exc} Received {len(received)}/{expected} bytes in "
                          f"{(time.monotonic() - started) * 1000:.0f} ms; "
                          f"RX={bytes(received[:96]).hex(' ') or '<none>'}.")
                error = SerialResponseTimeout if isinstance(exc, TimeoutError) else SerialTransactionError
                raise error(detail) from exc
            finally:
                self._last_exchange = time.monotonic()
                device.timeout = self.timeout

    def _read(self, register: int, *, retry=True) -> bytes:
        request = build_read(self.address, register)
        try:
            return self._exchange(request)
        except SerialResponseTimeout as first:
            # A read has no setting side effect. Never replay an FC06 write;
            # never retry CRC/address/function/model errors. Stop requests and
            # disable-readback calls suppress even this one bounded read retry.
            if not retry or not self.read_retry_allowed():
                raise
            try:
                return self._exchange(request)
            except Exception as second:
                raise type(second)(f"Read failed after one retry. First: {first} Retry: {second}") from second

    def _write(self, register: int, value: int) -> None:
        request = build_write(self.address, register, value)
        with self._lock:
            # Parameter writes need controller quiet time after the previous
            # transaction. Output commands retain their existing fast timing.
            if register in SP_REGISTERS or register in HY_REGISTERS:
                remaining = 0.2 - (time.monotonic() - self._last_exchange)
                if remaining > 0.:
                    time.sleep(remaining)
            self._exchange(request)

    def read_snapshot(self, *, retry=True) -> list[dict]:
        with self._lock:
            channels = parse_snapshot(self._read(0xFE, retry=retry))
            self.last_snapshot_received_at = time.monotonic()
            for i, channel in enumerate(channels):
                if self._parameters:
                    channel["parameters"] = copy.deepcopy(self._parameters[i])
                    channel["parameters"]["sp"] = channel["sp"]
            self._channels = channels
            observer = getattr(self, 'native_readback_observer', None)
            if callable(observer):observer(copy.deepcopy(channels), self.last_snapshot_received_at)
            return copy.deepcopy(channels)

    def read_parameters(self) -> list[dict]:
        with self._lock:
            channels = self.read_snapshot()
            self._parameters = parse_parameters(self._read(0xFD), [c["decimals"] for c in channels])
            self.last_parameters_received_at = time.monotonic()
            return copy.deepcopy(self._parameters)

    def read_profile_snapshot(self, *, should_cancel):
        """FE/FD/FE provenance read: no writes/retries, Stop between frames."""
        def check():
            if should_cancel():
                raise ProfileReadCancelled("Native profile refresh superseded")
        with self._lock:
            check()
            first = parse_snapshot(self._read(0xFE, retry=False))
            if any(c.get("output_disabled") is not True for c in first):
                raise SerialTransactionError("Provenance refresh requires confirmed idle outputs")
            check()
            parameters = parse_parameters(self._read(0xFD, retry=False), [c["decimals"] for c in first])
            parameters_at = time.monotonic()
            check()
            final = parse_snapshot(self._read(0xFE, retry=False))
            observed_at = time.monotonic()
            check()
            if any(c.get("output_disabled") is not True for c in final):
                raise SerialTransactionError("Output state changed during idle profile refresh")
            if [c["decimals"] for c in final] != [c["decimals"] for c in first]:
                raise SerialTransactionError("Decimal identity changed during full profile refresh")
            for channel, params in zip(final, parameters):
                channel["parameters"] = copy.deepcopy(params)
                channel["parameters"]["sp"] = channel["sp"]
            self._parameters = copy.deepcopy(parameters)
            self._channels = copy.deepcopy(final)
            self.last_parameters_received_at = parameters_at
            self.last_snapshot_received_at = observed_at
            observer = getattr(self, 'native_readback_observer', None)
            if callable(observer):observer(copy.deepcopy(final), observed_at)
            return dict(channels=copy.deepcopy(final), parameters_received_at=parameters_at,
                        observed_at=observed_at)

    def set_setpoint(self, channel: int, value: float) -> None:
        index = _channel(channel)
        if isinstance(value, bool):
            raise ValueError("Setpoint must be a valid number.")
        try:
            number = Decimal(str(value))
        except (InvalidOperation, ValueError) as exc:
            raise ValueError("Setpoint must be a valid number.") from exc
        if not number.is_finite():
            raise ValueError("Setpoint must be a finite number.")
        with self._lock:
            # Refresh limits/decimal metadata before this safety-relevant write.
            parameters = self.read_parameters()[index]
            decimals = self._channels[index]["decimals"]
            scaled = number * (10 ** decimals)
            if scaled != scaled.to_integral_value():
                raise ValueError(f"CH{channel} supports {decimals} decimal places.")
            raw = int(scaled)
            if not -1999 <= raw <= 9999:
                raise ValueError("Setpoint is outside the original driver range.")
            lower, upper = Decimal(str(parameters["psl"])), Decimal(str(parameters["psh"]))
            if lower > upper or not lower <= number <= upper:
                raise ValueError(f"CH{channel} setpoint must be within its current PSL/PSH range: {lower}–{upper}.")
            self._write(SP_REGISTERS[index], raw)
            actual = self.read_snapshot()[index]
            if actual["sp_raw"] != raw or actual["decimals"] != decimals:
                raise RuntimeError(f"CH{channel} SP readback does not match; the controller reports {actual['sp']}.")

    def set_output_disabled(self, channel: int, disabled: bool) -> list[dict]:
        index = _channel(channel)
        if not isinstance(disabled, bool):
            raise ValueError("Output-disabled state must be true or false.")
        with self._lock:
            write_timeout = None
            readback_timeout = None
            try:
                self._write(OUTPUT_REGISTERS[index], int(disabled))
            except SerialResponseTimeout as exc:
                # A lost echo does not establish that the write failed. Never
                # replay ENABLE (especially racing Stop); first reconcile using
                # fresh, normally validated four-channel FE snapshots.
                write_timeout = exc
                recovery = {"channel": channel, "disabled": disabled,
                            "error": str(exc), "status": "unconfirmed", "off_reassertions": 0}
                self._output_recovery_history.append(recovery)
            try:
                channels = self.read_snapshot(retry=not disabled and write_timeout is None)
            except SerialResponseTimeout as exc:
                if write_timeout is None:
                    if not disabled:
                        raise
                    # The valid OFF echo confirms acceptance, not OFF state.
                    # One fresh read may recover a lost FE without another write.
                    readback_timeout = reconciliation_error = exc
                    recovery = {"channel": channel, "disabled": disabled,
                                "error": str(exc), "status": "unconfirmed", "off_reassertions": 0}
                    self._output_recovery_history.append(recovery)
                else:
                    reconciliation_error = write_timeout
                    write_timeout.add_note(f"Output readback reconciliation failed: {exc}")
                # Respect Stop before and after the quiet interval: spending an
                # extra read on this channel must not delay OFF to other loads.
                if not self.read_retry_allowed():
                    raise reconciliation_error
                time.sleep(.05)
                if not self.read_retry_allowed():
                    raise reconciliation_error
                try:
                    channels = self.read_snapshot(retry=False)
                except Exception as retry_exc:
                    reconciliation_error.add_note(f"Output readback reconciliation retry failed: {retry_exc}")
                    raise reconciliation_error
            except Exception as exc:
                if write_timeout is not None:
                    write_timeout.add_note(f"Output readback reconciliation failed: {exc}")
                    raise write_timeout
                raise
            actual = channels[index]
            if actual["output_disabled"] != disabled:
                if write_timeout is not None:
                    if disabled:
                        # A fresh still-ON read proves the requested OFF has not
                        # been achieved. OFF is idempotent and cannot energize a
                        # load: permit exactly one reassertion, even during Stop.
                        # No retry callback may veto this safety-only command.
                        recovery["off_reassertions"] = 1
                        write_timeout.add_note(f"CH{channel} still enabled after lost disable echo; reasserting OFF once.")
                        time.sleep(.05)
                        try:
                            try:
                                self._write(OUTPUT_REGISTERS[index], 1)
                            except SerialResponseTimeout as retry_timeout:
                                # The second echo can also be lost. Only a fresh
                                # readback, never an echo alone, proves OFF.
                                write_timeout.add_note(f"OFF reassertion echo missing: {retry_timeout}")
                            channels = self.read_snapshot(retry=False)
                            if not channels[index]["output_disabled"]:
                                raise RuntimeError(f"CH{channel} remains enabled after the bounded OFF reassertion.")
                        except Exception as retry_exc:
                            write_timeout.add_note(f"OFF reassertion did not confirm disabled=True: {retry_exc}")
                            raise write_timeout
                        self._confirm_output_recovery(recovery, "confirmed_off_after_reassertion")
                        return channels
                    opposite = index + 1 if index % 2 == 0 else index - 1
                    if not disabled and actual["output_disabled"] and channels[opposite]["output_disabled"]:
                        raise SafeEnableDeferred(channel, channels, write_timeout) from write_timeout
                    write_timeout.add_note(
                        f"CH{channel} output readback reconciliation did not confirm disabled={disabled}."
                    )
                    raise write_timeout
                raise RuntimeError(f"CH{channel} output-disabled state was not confirmed by controller readback.")
            # The interlock can consume this already validated snapshot instead
            # of issuing a redundant second FE read immediately after enable.
            if write_timeout is not None:
                self._confirm_output_recovery(recovery, "confirmed_by_readback")
            elif readback_timeout is not None:
                self._confirm_output_recovery(recovery, "confirmed_off_after_readback_retry")
            return channels

    def set_hysteresis(self, channel: int, value: float) -> list[dict]:
        """Set only this channel's HY while its complete pair is disabled.

        Returns a fresh verified full parameter snapshot. The caller owns any
        original-profile persistence/restoration and must serialize this with
        target changes and control. No write is replayed or output enabled.
        """
        index = _channel(channel)
        if isinstance(value, bool):
            raise ValueError("Hysteresis must be a valid number.")
        try:
            number = Decimal(str(value))
        except (InvalidOperation, ValueError) as exc:
            raise ValueError("Hysteresis must be a valid number.") from exc
        if not number.is_finite():
            raise ValueError("Hysteresis must be a finite number.")
        pair = range(index // 2 * 2, index // 2 * 2 + 2)
        with self._lock:
            before = self.read_parameters()
            before_decimals = [c["decimals"] for c in self._channels]
            if any(not self._channels[i]["output_disabled"] for i in pair):
                raise ValueError("Both pair outputs must be confirmed disabled before changing HY.")
            decimals = before_decimals[index]
            scaled = number * (10 ** decimals)
            if scaled != scaled.to_integral_value():
                raise ValueError(f"CH{channel} supports {decimals} decimal places.")
            raw = int(scaled)
            if not 1 <= raw <= 1000:
                raise ValueError("Hysteresis is outside the original driver range of raw 1–1000.")
            if Decimal(str(before[index]["hy"])) == number:
                return copy.deepcopy(before)
            self._write(HY_REGISTERS[index], raw)
            after = self.read_parameters()
            if [c["decimals"] for c in self._channels] != before_decimals:
                raise RuntimeError("Decimal precision changed during HY verification; the result is unconfirmed.")
            if any(not self._channels[i]["output_disabled"] for i in pair):
                raise RuntimeError("Pair output-disable readback was lost during HY verification.")
            if Decimal(str(after[index]["hy"])) != number:
                raise RuntimeError(f"CH{channel} HY readback does not match; the controller reports {after[index]['hy']}.")
            expected = copy.deepcopy(before)
            expected[index]["hy"] = after[index]["hy"]
            if after != expected:
                raise RuntimeError("An unrelated controller parameter changed during HY verification.")
            return copy.deepcopy(after)
