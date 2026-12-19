"""Sampled actuator readback for the offline trend and its printed PNG."""

from array import array
from bisect import bisect_left, bisect_right
import math

from operator_export import output_state


UNKNOWN, OFF, ON = 0, 1, 2
_NAMES = ("Unknown", "Off", "On")
_CODES = dict(zip(_NAMES, (UNKNOWN, OFF, ON)))
_ACTUATORS = ("Cooling", "Heating", "Drying", "Humidifying")
_FRIENDLY = ("Cooling", "Heating", "Dehumidifying", "Humidifying")
_GAP_SECONDS = 15


class StateTimeline:
    """A double timestamp and five compact bytes per original timed observation.

    Status sampling is independent of the bounded temperature/humidity curve.
    A momentary observed pulse therefore survives even within a very wide
    time bin. Reads between conflicting observations return Unknown.
    """

    def __init__(self, header):
        names = {}
        for i, label in enumerate(header):
            key = label.strip().casefold()
            if key and key in names:
                raise ValueError(
                    f"The CSV contains more than one {label.strip()} column."
                )
            names[key] = i
        self._compact = [names.get(name.casefold()) for name in _ACTUATORS]
        self._raw = {}
        for channel, label in enumerate(_FRIENDLY, 1):
            for key, suffix in (
                ("disabled", "Output_Disabled"),
                ("output", "Output_pct"),
                ("reported_on", "Reported_On"),
            ):
                raw = f"{key}{channel}"
                idx = names.get(
                    raw, names.get(f"CH{channel}_{label}_{suffix}".casefold())
                )
                if idx is not None:
                    self._raw[raw] = idx
        self.available = any(i is not None for i in self._compact) or bool(self._raw)
        self._times = array("d")
        self._states = tuple(bytearray() for _ in _ACTUATORS)
        self._breaks = bytearray()
        self._next_break = False

    def break_before_next(self):
        self._next_break = True

    def append(self, elapsed, row, *, valid):
        if not self.available:
            return
        if not math.isfinite(elapsed) or (self._times and elapsed < self._times[-1]):
            raise ValueError("Actuator times must be finite and in recording order.")
        self._breaks.append(
            self._next_break
            or bool(self._times and elapsed - self._times[-1] > _GAP_SECONDS)
        )
        self._next_break = False
        self._times.append(elapsed)
        raw = (
            {key: row[i] if i < len(row) else "" for key, i in self._raw.items()}
            if valid
            else {}
        )
        for i, index in enumerate(self._compact):
            code = UNKNOWN
            if valid and index is not None and index < len(row):
                code = {"on": ON, "off": OFF}.get(row[index].strip().lower(), UNKNOWN)
            elif valid and index is None and raw:
                code = _CODES[output_state(raw, i + 1)]
            self._states[i].append(code)

    def nearest_time(self, elapsed):
        """Snap to an observed timestamp only inside unbroken recorded coverage."""
        if (
            not self._times
            or not math.isfinite(elapsed)
            or elapsed < self._times[0]
            or elapsed > self._times[-1]
        ):
            return None
        right = bisect_right(self._times, elapsed)
        left_time = self._times[right - 1]
        if left_time == elapsed:
            return left_time
        if self._breaks[right]:
            return None
        right_time = self._times[right]
        return left_time if elapsed - left_time <= right_time - elapsed else right_time

    def at(self, elapsed):
        """Read a sampled state; never project past a gap or a transition."""
        unknown = ("Unknown",) * 4
        if (
            not self._times
            or not math.isfinite(elapsed)
            or elapsed < self._times[0]
            or elapsed > self._times[-1]
        ):
            return unknown
        right = bisect_right(self._times, elapsed)
        left = right - 1
        if self._times[left] == elapsed:
            return tuple(_NAMES[channel[left]] for channel in self._states)
        if self._breaks[right]:
            return unknown
        return tuple(
            _NAMES[channel[left]] if channel[left] == channel[right] else "Unknown"
            for channel in self._states
        )

    def pixel_bins(self, xmin, xmax, width):
        """Return four display-width strips of UNKNOWN, OFF and ON.

        Interior pixels connect matching, observed endpoint states. Gaps stay
        empty. If multiple samples land in one pixel, any observed On wins.
        """
        if (
            width < 1
            or not math.isfinite(xmin)
            or not math.isfinite(xmax)
            or xmax <= xmin
        ):
            raise ValueError(
                "A finite, positive chart width and time range are required."
            )
        strips = tuple(bytearray(width) for _ in self._states)
        if not self._times:
            return strips
        scale = (width - 1) / (xmax - xmin)
        first = max(0, bisect_left(self._times, xmin) - 1)
        stop = min(len(self._times), bisect_right(self._times, xmax) + 1)
        previous_pixel = None
        for i in range(first, stop):
            time = self._times[i]
            pixel = round((time - xmin) * scale)
            point_visible = xmin <= time <= xmax
            connected = previous_pixel is not None and not self._breaks[i]
            start = max(0, previous_pixel + 1) if connected else 0
            end = min(width, pixel)
            for channel, strip in zip(self._states, strips):
                value = channel[i]
                if (
                    connected
                    and start < end
                    and value != UNKNOWN
                    and value == channel[i - 1]
                ):
                    strip[start:end] = bytes([value]) * (end - start)
                if point_visible and value > strip[pixel]:
                    strip[pixel] = value
            previous_pixel = pixel
        return strips
