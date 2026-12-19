"""Project recorded controller samples into the eight-column operator export."""

import csv
import io
from decimal import Decimal, InvalidOperation

from timebase import eastern_iso


HEADERS = (
    "Time (ET)",
    "Elapsed_s",
    "Temperature_Mean_C",
    "Humidity_Mean_pctRH",
    "Cooling",
    "Heating",
    "Drying",
    "Humidifying",
)


def flag(value):
    """An absent flag is distinct from False, including on older recordings."""
    return {"true": True, "false": False, "1": True, "0": False}.get(
        (value or "").strip().lower()
    )


def number(value):
    try:
        parsed = Decimal((value or "").strip())
    except InvalidOperation:
        return None
    return parsed if parsed.is_finite() else None


def timestamp(row):
    for name in ("timestamp", "timestamp_eastern"):
        try:
            return eastern_iso(row.get(name) or "")
        except (ValueError, OverflowError):
            continue
    return ""


def pair_mean(row, pair, channels):
    # Current recordings carry pair and probe health flags. Earlier firmware
    # used an empty PV for a bad probe and did not write those flags.
    health_keys = [pair + "_valid", *(f"sensor_valid{i}" for i in channels)]
    if any(key in row and flag(row[key]) is not True for key in health_keys):
        return ""
    probes = [number(row.get(f"pv{i}")) for i in channels]
    if any(value is None for value in probes):
        return ""
    measured = number(row.get(pair + "_mean"))
    if measured is None:
        measured = (probes[0] + probes[1]) / 2
    return format(measured, ".2f").rstrip("0").rstrip(".")


def output_state(row, channel):
    disabled = flag(row.get(f"disabled{channel}"))
    if disabled is None:
        return "Unknown"
    if disabled:
        working = False
    else:
        percent = number(row.get(f"output{channel}"))
        if percent is None or not 0 <= percent <= 100:
            return "Unknown"
        working = percent > 0
    # A saved reported flag, when available, must agree with the readback.
    key = f"reported_on{channel}"
    if key in row and flag(row[key]) is not working:
        return "Unknown"
    return "On" if working else "Off"


def operator_csv(text):
    """Return one output row per saved sample, with invalid measurements blank."""
    records = csv.DictReader(io.StringIO(text.lstrip("\ufeff"), newline=""))
    if not records.fieldnames:
        raise ValueError("The recording has no CSV data.")
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\r\n")
    writer.writerow(HEADERS)
    for row in records:
        elapsed = row.get("elapsed_s") or ""
        clocks = [timestamp(row), elapsed if number(elapsed) is not None else ""]
        if flag(row.get("valid")) is not True:
            writer.writerow(
                [*clocks, "", "", "Unknown", "Unknown", "Unknown", "Unknown"]
            )
            continue
        writer.writerow(
            [
                *clocks,
                pair_mean(row, "temperature", (1, 2)),
                pair_mean(row, "humidity", (3, 4)),
                *(output_state(row, channel) for channel in range(1, 5)),
            ]
        )
    return stream.getvalue().encode("utf-8-sig")
