"""Opt-in observation handover across one verified, brief application restart.

Only raw measurements and reported output are imported. No serialized model,
integral, duty credit, permission flag or learned gain is trusted from disk.
"""
from __future__ import annotations

import copy
import csv
from datetime import datetime
import hashlib
import io
import json
import math
from pathlib import Path
import re

from control_profile import device_identity, restoration_is_verified


MAX_PAUSE_S = 120.
OBSERVATION_WINDOW_S = 900.
MAX_CSV_TAIL_BYTES = 4 * 1024 * 1024


class HandoverError(ValueError):
    pass


def timestamp(value):
    if not isinstance(value, str):
        raise HandoverError("Observation timestamp is missing")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HandoverError("Observation timestamp is invalid") from exc
    if parsed.tzinfo is None:
        raise HandoverError("Observation timestamp needs an explicit time zone")
    return parsed.timestamp()


def number(value):
    if isinstance(value, bool):
        raise HandoverError("Observation value is invalid")
    try:
        result = float(value)
    except (ValueError, TypeError) as exc:
        raise HandoverError("Observation value is missing or invalid") from exc
    if not math.isfinite(result):
        raise HandoverError("Observation value is not finite")
    return result


def boolean(value):
    if value is True or value == "True" or value == "true":
        return True
    if value is False or value == "False" or value == "false":
        return False
    raise HandoverError("Observation output or validity flag is invalid")


def same_targets(a, b):
    return (isinstance(a, list) and isinstance(b, list) and len(a) == len(b) == 4
            and all(x is None and y is None or x is not None and y is not None
                    and abs(number(x) - number(y)) < 1e-7 for x, y in zip(a, b)))


def load_observations(directory, run_id, *, channels, mode, port, address, engine,
                      targets, control_mode, now_utc, now_mono):
    if not isinstance(run_id, str) or not re.fullmatch(r"[0-9]{8}-[0-9]{6}-[a-f0-9]{6}", run_id):
        raise HandoverError("Handover run ID is invalid")
    directory = Path(directory)
    metadata_path = directory / "run.json"
    if metadata_path.stat().st_size > 2 * 1024 * 1024:
        raise HandoverError("Handover metadata is too large")
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    if not isinstance(metadata, dict) or metadata.get("id") != run_id or metadata.get("status") != "stopped":
        raise HandoverError("Prior experiment must have completed a normal verified Stop")
    if mode != "serial" or metadata.get("mode") != "serial":
        raise HandoverError("Handover requires the same physical controller")
    if (str(metadata.get("port", "")).upper() != str(port).upper() or metadata.get("address") != address):
        raise HandoverError("Controller port or address differs from the prior run")
    if (engine not in ("classic", "software") or metadata.get("control_engine") != engine
            or control_mode != "hold" or metadata.get("control_mode") != control_mode
            or metadata.get("operation", "experiment") != "experiment"):
        raise HandoverError("Prior and new feedback engine and Hold mode must match")
    if not same_targets(metadata.get("setpoints"), list(targets)) or targets[2] is None:
        raise HandoverError("Prior and new selected targets must match")
    ended = timestamp(metadata.get("ended_at"))
    if not -2. <= now_utc - ended <= MAX_PAUSE_S:
        raise HandoverError("Prior experiment is not within the two-minute restart window")
    profile = copy.deepcopy(metadata.get("hardware_profile"))
    if not isinstance(profile, dict):
        raise HandoverError("Prior controller profile is unavailable")
    if isinstance(metadata.get("profile_restoration"), dict):
        profile["restoration"] = metadata["profile_restoration"]
    if not restoration_is_verified(profile):
        raise HandoverError("Prior all-output Stop and original settings restoration are unconfirmed")
    if device_identity(channels, mode, address) != profile.get("identity"):
        raise HandoverError("Physical controller configuration differs from the prior run")
    for index, channel in enumerate(channels):
        if channel.get("output_disabled") is not True or channel.get("sensor_error"):
            raise HandoverError("Current controller needs valid sensors and all outputs confirmed off")
        if (abs(number(channel.get("sp")) - number(profile["restore_setpoints"][index])) > 1e-7
                or abs(number(channel.get("parameters", {}).get("hy")) - number(profile["original_hysteresis"][index])) > 1e-7):
            raise HandoverError("Restored current SP/HY differs from the verified prior profile")
    csv_path = directory / "samples.csv"
    with csv_path.open("rb") as stream:
        header = stream.readline().decode("utf-8-sig").strip()
        header_end = stream.tell()
        stream.seek(0, 2)
        size = stream.tell()
        offset = max(header_end, size - MAX_CSV_TAIL_BYTES)
        stream.seek(offset)
        if offset > header_end:
            stream.readline()  # Discard one possibly partial leading record.
        tail = stream.read(MAX_CSV_TAIL_BYTES)
    if not tail or not tail.endswith((b"\n", b"\r")):
        raise HandoverError("Prior CSV is incomplete")
    rows = list(csv.DictReader(io.StringIO(header + "\n" + tail.decode("utf-8"))))[-2000:]
    if not rows:
        raise HandoverError("Prior raw observations are unavailable")
    last = rows[-1]
    last_utc = timestamp(last.get("timestamp"))
    if not -2. <= now_utc - last_utc <= MAX_PAUSE_S or last_utc > ended + 2.:
        raise HandoverError("Prior raw observations are stale or inconsistent with Stop")
    if not boolean(last.get("valid")) or not all(boolean(last.get(f"disabled{i}")) for i in range(1, 5)):
        raise HandoverError("The final raw sample does not confirm all four outputs off")
    last_values = [number(last.get(f"pv{i}")) for i in range(1, 5)]
    for index, channel in enumerate(channels):
        limit = 1. if index < 2 else 2.
        if abs(number(channel.get("pv")) - last_values[index]) > limit:
            raise HandoverError("Current temperature or humidity no longer matches the prior observation context")
    observations = []
    last_stamp = None
    for row in rows:
        try:
            stamp = timestamp(row.get("timestamp"))
            if stamp < now_utc - OBSERVATION_WINDOW_S:
                continue
            if stamp > now_utc + 2 or stamp > ended + 2 or (last_stamp is not None and stamp < last_stamp):
                raise HandoverError("Prior samples are not chronologically valid")
            last_stamp = stamp
            if not boolean(row.get("valid")):
                raise HandoverError("A raw sample is invalid")
            if row.get("control_engine", engine) != engine:
                raise HandoverError("Raw feedback engine changed")
            selected = [None if not row.get("temperature_target") else number(row["temperature_target"])] * 2
            selected += [None if not row.get("humidity_target") else number(row["humidity_target"])] * 2
            if not same_targets(selected, list(targets)):
                raise HandoverError("Raw target context changed")
            values = [number(row.get(f"pv{i}")) for i in range(1, 5)]
            disabled = [boolean(row.get(f"disabled{i}")) for i in range(1, 5)]
            outputs = [number(row.get(f"output{i}")) for i in range(1, 5)]
            if any(not 0 <= value <= 100 for value in outputs):
                raise HandoverError("Reported output is outside its valid range")
            if not disabled[2] and not disabled[3]:
                raise HandoverError("Opposing humidity permissions overlapped")
            active = [i for i in (2, 3) if not disabled[i] and outputs[i] > 0]
            direction = -1 if active == [2] else 1 if active == [3] else 0
            observation = dict(now=now_mono - (now_utc - stamp),
                pv=values[2] if engine == "classic" else (values[2] + values[3]) / 2,
                temperature=(values[0] + values[1]) / 2,
                output=outputs[active[0]] if active else 0., direction=direction)
            if observations and observation["now"] == observations[-1]["now"]:
                observations[-1] = observation
            else:
                observations.append(observation)
        except (HandoverError, ValueError, TypeError):
            # Do not splice across invalid samples or different target regimes.
            observations = []
    if len(observations) < 20 or observations[-1]["now"] - observations[0]["now"] < 60.:
        raise HandoverError("At least one minute of contiguous valid raw context is required")
    return dict(observations=observations, provenance=dict(source_run_id=run_id,
        source_csv_tail_sha256=hashlib.sha256(tail).hexdigest(), observations=len(observations),
        last_sample_at=last["timestamp"], prior_ended_at=metadata["ended_at"],
        restart_age_s=round(now_utc - ended, 3), observation_age_s=round(now_utc - last_utc, 3),
        remap_utc=now_utc, remap_monotonic=now_mono, state_source="raw_observations_only"))
