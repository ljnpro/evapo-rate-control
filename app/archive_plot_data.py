"""Read R51 operator exports and raw run recordings for the offline trend view."""

from __future__ import annotations

from contextlib import contextmanager
import csv
from dataclasses import dataclass
from datetime import datetime
import io
import math
from pathlib import Path

from archive_plot_states import StateTimeline


class _Prefix(io.RawIOBase):
    """Expose only bytes that belonged to the snapshot when the run was selected."""

    def __init__(self, stream, limit):
        self.stream = stream
        self.remaining = limit

    def readable(self):
        return True

    def readinto(self, target):
        size = self.stream.readinto(memoryview(target)[: self.remaining])
        self.remaining -= size
        return size


@contextmanager
def _open_csv(path, byte_limit):
    if byte_limit is None:
        with Path(path).open(encoding="utf-8-sig", newline="") as stream:
            yield stream
        return
    if byte_limit < 0:
        raise ValueError("Invalid recording snapshot length.")
    with Path(path).open("rb") as binary:
        with io.TextIOWrapper(
            io.BufferedReader(_Prefix(binary, byte_limit)),
            encoding="utf-8-sig",
            newline="",
        ) as stream:
            yield stream


def _number(text):
    try:
        value = float(text)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def _cell(row, index):
    return row[index].strip() if index is not None and index < len(row) else ""


def _permitted(row, index):
    return index is None or _cell(row, index).lower() in ("true", "1", "yes")


def _instant(text):
    if not text:
        return None
    try:
        value = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if value.utcoffset() is not None:
            return value.timestamp()
    except (ValueError, OverflowError, OSError):
        pass
    return None


class _Columns:
    def __init__(self, header):
        self.header = [key.strip().casefold() for key in header]

    def lookup(self, *options):
        for option in options:
            name = option.casefold()
            if name in self.header:
                if self.header.count(name) != 1:
                    raise ValueError(f"The CSV contains more than one {option} column.")
                return self.header.index(name)
        return None


class _Pair:
    def __init__(self, columns, name, unit, channels):
        self.mean = columns.lookup(f"{name}_Mean_{unit}", f"{name}_mean")
        self.valid = columns.lookup(f"{name}_Readings_Valid", f"{name}_valid")
        self.probes = []
        self.probe_flags = []
        for number, label in channels:
            channel = f"CH{number}_{label}"
            self.probes.append(columns.lookup(f"{channel}_PV_{unit}", f"pv{number}"))
            self.probe_flags.append(
                columns.lookup(f"{channel}_Sensor_Valid", f"sensor_valid{number}")
            )

    @property
    def available(self):
        return self.mean is not None or all(index is not None for index in self.probes)

    def read(self, row):
        if not _permitted(row, self.valid) or not all(
            _permitted(row, i) for i in self.probe_flags
        ):
            return None
        mean = _number(_cell(row, self.mean))
        if not all(index is not None for index in self.probes):
            return mean
        a, b = (_number(_cell(row, index)) for index in self.probes)
        if a is None or b is None:
            return None
        return mean if mean is not None else a * 0.5 + b * 0.5


@dataclass(slots=True)
class _Sample:
    row: int
    elapsed: float
    values: tuple
    segments: tuple


class _Bucket:
    """Time-ordered representatives of one block, including both channels' extrema."""

    def __init__(self):
        self.count = 0
        self.first = self.last = None
        self.low = [None, None]
        self.high = [None, None]
        self.missing = [None, None]

    def add(self, sample):
        if self.first is None:
            self.first = sample
        self.last = sample
        self.count += 1
        for i, value in enumerate(sample.values):
            if value is None:
                if self.missing[i] is None:
                    self.missing[i] = sample
                continue
            if self.low[i] is None or value < self.low[i].values[i]:
                self.low[i] = sample
            if self.high[i] is None or value > self.high[i].values[i]:
                self.high[i] = sample

    def representatives(self):
        items = (self.first, self.last, *self.low, *self.high, *self.missing)
        by_row = {s.row: s for s in items if s is not None}
        return [by_row[i] for i in sorted(by_row)]

    def merge(self, later):
        count = self.count + later.count
        for sample in later.representatives():
            self.add(sample)
        self.count = count
        return self


class _Envelope:
    """Double the bucket width as a stream grows. Memory is independent of run length."""

    def __init__(self):
        self.buckets = []
        self.width = 1
        self.current = _Bucket()

    def add(self, sample):
        self.current.add(sample)
        if self.current.count < self.width:
            return
        self.buckets.append(self.current)
        self.current = _Bucket()
        if len(self.buckets) == 1024:
            self.buckets = [
                self.buckets[i].merge(self.buckets[i + 1])
                for i in range(0, len(self.buckets), 2)
            ]
            self.width *= 2

    def points(self):
        points = []
        previous = None
        for bucket in [*self.buckets, self.current]:
            for sample in bucket.representatives():
                if previous is not None:
                    broken = [
                        a is not None
                        and b is not None
                        and previous.segments[i] != sample.segments[i]
                        for i, (a, b) in enumerate(zip(previous.values, sample.values))
                    ]
                    if any(broken):
                        # Keep the unaffected series connected to its known current
                        # observation while breaking the segment in the other series.
                        points.append(
                            [
                                sample.elapsed,
                                *[
                                    None if cut else value
                                    for cut, value in zip(broken, sample.values)
                                ],
                            ]
                        )
                points.append([sample.elapsed, *sample.values])
                previous = sample
        return points


def _parse(stream, title):
    reader = csv.reader(stream, strict=True)
    header = next(reader, None)
    if not header:
        raise ValueError("This CSV is empty.")
    columns = _Columns(header)
    elapsed_index = columns.lookup("Elapsed_s")
    clock_indices = [
        columns.lookup(*options)
        for options in (
            ("Time (UTC)", "timestamp", "Timestamp_UTC"),
            ("Time (ET)", "timestamp_eastern", "Timestamp_Eastern"),
        )
    ]
    if elapsed_index is None and all(index is None for index in clock_indices):
        raise ValueError(
            "This CSV needs an Elapsed_s column or a timestamp with a UTC offset."
        )
    temperature = _Pair(columns, "Temperature", "C", [(1, "Cooling"), (2, "Heating")])
    humidity = _Pair(
        columns, "Humidity", "pctRH", [(3, "Dehumidifying"), (4, "Humidifying")]
    )
    if not (temperature.available or humidity.available):
        raise ValueError(
            "No chamber temperature or humidity columns were found. Open an R51 export or samples.csv."
        )

    # Compact operator CSV has no setpoints. Never infer these from measurements.
    targets = [
        columns.lookup("temperature_target", "Temperature_Target_C"),
        columns.lookup("humidity_target", "Humidity_Target_pctRH"),
    ]
    enabled = [
        columns.lookup("temperature_enabled", "Temperature_Control_Enabled"),
        columns.lookup("humidity_enabled", "Humidity_Control_Enabled"),
    ]
    mode = columns.lookup("mode")
    simulated = str(title).startswith("Simulation - ")
    steps = [[], []]
    interrupted = False
    gaps = []
    states = StateTimeline(header)
    sample_valid = columns.lookup("Sample_Valid", "valid")
    anchor_epoch = prior_elapsed = None
    previous_valid = (False, False)
    segments = [0, 0]
    count = 0
    has_data = False
    envelope = _Envelope()
    for row in reader:
        if not row or not any(row):
            continue
        elapsed = _number(_cell(row, elapsed_index))
        if elapsed is None or anchor_epoch is None:
            instant = None
            for index in clock_indices:
                instant = _instant(_cell(row, index))
                if instant is not None:
                    break
            if instant is not None:
                if anchor_epoch is None:
                    anchor_epoch = instant - (elapsed if elapsed is not None else 0)
                if elapsed is None:
                    elapsed = round(instant - anchor_epoch, 6)
        if elapsed is None:
            interrupted = True
            if states.available:
                states.break_before_next()
            previous_valid = (False, False)
            continue
        if elapsed < 0 or (prior_elapsed is not None and elapsed < prior_elapsed):
            raise ValueError(
                "Time goes backward in this CSV. Open one run with its rows in time order."
            )
        count += 1
        valid = _permitted(row, sample_valid)
        if states.available:
            states.append(elapsed, row, valid=valid)
        values = (temperature.read(row), humidity.read(row)) if valid else (None, None)
        # Match the live chart. sample_interval_s measures the gap just seen,
        # so using it as nominal cadence would conceal a missed acquisition.
        gap = prior_elapsed is not None and (
            interrupted or elapsed - prior_elapsed > 15
        )
        simulated |= _cell(row, mode).casefold() == "simulation"
        if gap:
            gaps.append((prior_elapsed, elapsed))
        interrupted = False
        for i, col in enumerate(targets):
            if col is None:
                continue
            desired = (
                _number(_cell(row, col))
                if valid and _permitted(row, enabled[i])
                else None
            )
            if gap and steps[i]:
                steps[i].append((prior_elapsed, None))
            if not steps[i] or desired != steps[i][-1][1]:
                steps[i].append((elapsed, desired))
        for i, value in enumerate(values):
            if value is not None and (not previous_valid[i] or gap):
                segments[i] += 1
                has_data = True
        envelope.add(_Sample(count, elapsed, values, tuple(segments)))
        prior_elapsed = elapsed
        previous_valid = tuple(value is not None for value in values)
    if not has_data:
        raise ValueError(
            "No valid timed temperature or humidity readings were found in this CSV."
        )
    return {
        "title": str(title),
        "rows": count,
        "points": envelope.points(),
        "states": states if states.available else None,
        "targets": steps,
        "gaps": gaps,
        "simulation": simulated,
    }


def read_plot(path, title, *, byte_limit=None):
    """Return elapsed seconds and indicated pair means; missing readings remain gaps."""
    try:
        with _open_csv(path, byte_limit) as stream:
            return _parse(stream, title)
    except UnicodeError as error:
        raise ValueError(
            "This CSV could not be read as UTF-8. Save it as UTF-8 CSV and try again."
        ) from error
    except csv.Error as error:
        raise ValueError(f"Malformed CSV near a quoted field: {error}.") from error
