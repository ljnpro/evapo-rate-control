"""Offline, immutable exports of recorded target trajectories. Never imports the app."""
from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import shutil
import statistics
import sys
import tempfile
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "analysis" / "plot-deps"))
EASTERN = ZoneInfo("America/New_York")
VERSION = 1
GROUP_FIELDS = ("target_revision", "temperature_target", "humidity_target",
                "control_mode", "control_engine", "mode", "operation",
                "temperature_enabled", "humidity_enabled")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def instant(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("Timestamps require an explicit timezone offset or Z.")
    return parsed.astimezone(timezone.utc)


def times(value):
    stamp = instant(value)
    return {"original": value, "utc": stamp.isoformat(),
            "america_new_york": stamp.astimezone(EASTERN).isoformat()}


def safe(value):
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", str(value)).strip("_.") or "none"


def snapshot(path):
    # Read only the bytes present at open time; release the handle before parsing/plotting.
    with path.open("rb") as handle:
        return handle.read(os.fstat(handle.fileno()).st_size)


def read_rows(data):
    # Recorder CSV has one physical line per record. Incomplete final writes are omitted.
    complete = data[:data.rfind(b"\n") + 1]
    lines = complete.splitlines(keepends=True)
    if not lines:
        raise ValueError("No complete CSV header available.")
    header = next(csv.reader([lines[0].decode("utf-8-sig")], strict=True))
    rows = []
    previous = None
    for number, raw in enumerate(lines[1:], 1):
        values = next(csv.reader([raw.decode("utf-8")], strict=True))
        if len(values) != len(header):
            raise ValueError(f"Complete CSV row {number} has {len(values)} fields, expected {len(header)}.")
        row = dict(zip(header, values))
        stamp = instant(row["timestamp"])
        if previous is not None and stamp < previous:
            raise ValueError(f"CSV timestamps move backwards at row {number}; refusing to splice trajectories.")
        previous = stamp
        rows.append((number, row, raw, stamp))
    return lines[0], header, rows, complete, len(data) - len(complete)


def group_rows(rows):
    groups = []
    for item in rows:
        key = tuple(item[1].get(field, "") for field in GROUP_FIELDS)
        if not groups or groups[-1][0] != key:
            groups.append((key, []))
        groups[-1][1].append(item)
    return groups


def algorithm_epochs(rows, history):
    epochs = []
    for index, (source_row, row, _, _) in enumerate(rows):
        algorithm = row.get("control_algorithm", "unknown")
        if not epochs or epochs[-1]["algorithm"] != algorithm:
            events = [event for event in history if event.get("algorithm_version") == algorithm
                      and event.get("status") in ("initial", "applied")
                      and instant(event["timestamp"]) <= instant(row["timestamp"])]
            event = events[-1] if events else {}
            epochs.append(dict(algorithm=algorithm, first_export_row=index + 1,
                               first_source_row=source_row, first_observed_at=times(row["timestamp"]),
                               recorded_application_at=times(event["timestamp"]) if event else None,
                               sha256=event.get("sha256"), row_count=0))
        epochs[-1]["row_count"] += 1
        epochs[-1]["last_source_row"] = source_row
        epochs[-1]["last_observed_at"] = times(row["timestamp"])
    return epochs


def number(value):
    try:
        value = float(value)
        return value if math.isfinite(value) else math.nan
    except (TypeError, ValueError):
        return math.nan


def truth(row, field):
    return field not in row or row[field].lower() in ("true", "1")


def plot_group(folder, rows, metadata, detail, gap_seconds):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    first = rows[0][3]
    xs = [(item[3] - first).total_seconds() / 60 for item in rows]
    gaps = [False] + [(b[3] - a[3]).total_seconds() > gap_seconds for a, b in zip(rows, rows[1:])]
    title = (f"{metadata['run_id']} | revision {metadata['target_revision']} | "
             f"{metadata['state']} | {len(rows)} raw samples")
    start = metadata["start"]
    xlabel = f"Minutes from {start['utc']} UTC\nNew York: {start['america_new_york']}"

    def draw(ax, kind, zoom):
        channels = (1, 2) if kind == "temperature" else (3, 4)
        colors = ("#78a6d1", "#b0cce3", "#1261a0") if kind == "temperature" else ("#d9a071", "#edd0b2", "#bd5a17")
        valid_values = []
        for column, label, color, width in ((f"pv{channels[0]}", f"CH{channels[0]} raw", colors[0], .8),
                                             (f"pv{channels[1]}", f"CH{channels[1]} raw", colors[1], .8),
                                             (f"{kind}_mean", "Raw pair mean", colors[2], 1.2)):
            yy, xx = [], []
            for index, (_, row, _, _) in enumerate(rows):
                valid = truth(row, "valid") and truth(row, f"{kind}_valid")
                valid = valid and all(truth(row, f"sensor_valid{channel}") for channel in channels)
                value = number(row.get(column)) if valid else math.nan
                if gaps[index]:
                    xx.append(xs[index]); yy.append(math.nan)
                xx.append(xs[index]); yy.append(value)
                if math.isfinite(value):
                    valid_values.append(value)
            ax.plot(xx, yy, color=color, linewidth=width, label=label)
        target = number(rows[0][1].get(f"{kind}_target"))
        if math.isfinite(target):
            ax.axhline(target, color="#383838", linestyle="--", linewidth=1, label=f"Target {target:g}")
            valid_values.append(target)
        for epoch_index, epoch in enumerate(metadata["algorithm_epochs"]):
            x = xs[epoch["first_export_row"] - 1]
            ax.axvline(x, color="#555555", linestyle=":", linewidth=.8)
            ax.text(x, .97 - .08 * (epoch_index % 2), epoch["algorithm"].replace("predictive-duty-v2-", ""),
                    transform=ax.get_xaxis_transform(), fontsize=8, va="top")
        if zoom and valid_values:
            low, high = min(valid_values), max(valid_values)
            margin = max(.5 if kind == "temperature" else 1., (high-low) * .08)
            ax.set_ylim(low-margin, high+margin)
        else:
            ax.set_ylim((15, 72) if kind == "temperature" else (0, 100))
        ax.set_ylabel("Temperature (°C)" if kind == "temperature" else "Humidity (%RH)")
        ax.grid(alpha=.2); ax.legend(loc="lower right", fontsize=8, ncol=2)

    for zoom in ([False, True] if detail else [False]):
        suffix = "-detail" if zoom else ""
        for kinds, name in ((("temperature", "humidity"), "combined"), (("temperature",), "temperature"), (("humidity",), "humidity")):
            fig, axes = plt.subplots(len(kinds), 1, figsize=(13, 7 if len(kinds) == 2 else 4.7), squeeze=False)
            for ax, kind in zip(axes[:, 0], kinds):
                draw(ax, kind, zoom)
            axes[-1, 0].set_xlabel(xlabel, fontsize=8)
            fig.suptitle(title, fontsize=11)
            fig.tight_layout(rect=(0, 0, 1, .96))
            fig.savefig(folder / f"{name}{suffix}.png", dpi=150)
            plt.close(fig)


def atomic_file(path, data):
    if path.exists() and path.read_bytes() == data:
        return path
    temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
    temporary.write_bytes(data)
    try:
        os.replace(temporary, path)
        return path
    except PermissionError:
        fallback = path.with_name(f"{path.stem}-{datetime.now(timezone.utc):%Y%m%dT%H%M%S%fZ}{path.suffix}")
        os.replace(temporary, fallback)
        return fallback


def write_index(output):
    entries = []
    for path in sorted(output.glob("*/metadata.json")):
        meta = json.loads(path.read_text(encoding="utf-8"))
        entries.append(dict(group=path.parent.name, run_id=meta["run_id"], revision=meta["target_revision"],
                            temperature_target=meta["targets"]["temperature"], humidity_target=meta["targets"]["humidity"],
                            control_mode=meta["control_mode"], control_engine=meta["control_engine"],
                            start_utc=meta["start"]["utc"], end_utc=meta["end"]["utc"],
                            start_new_york=meta["start"]["america_new_york"], end_new_york=meta["end"]["america_new_york"],
                            rows=meta["row_count"], state=meta["state"],
                            algorithms=" -> ".join(e["algorithm"] for e in meta["algorithm_epochs"]),
                            segment_sha256=meta["segment_sha256"], source_sha256=meta["source"]["samples_complete_sha256"],
                            csv=str(path.parent / "raw.csv"), metadata=str(path), plot=str(path.parent / "combined.png")))
    json_path = atomic_file(output / "INDEX.json", json_bytes(entries))
    stream = io.StringIO(newline="")
    if entries:
        writer = csv.DictWriter(stream, fieldnames=list(entries[0])); writer.writeheader(); writer.writerows(entries)
    csv_path = atomic_file(output / "INDEX.csv", stream.getvalue().encode("utf-8-sig"))
    return json_path, csv_path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--revision", type=int)
    parser.add_argument("--start", type=instant, help="Inclusive ISO timestamp with timezone")
    parser.add_argument("--end", type=instant, help="Exclusive ISO timestamp with timezone")
    parser.add_argument("--detail", action="store_true", help="Also export detail-scale plots")
    parser.add_argument("--gap-seconds", type=float, default=3.)
    args = parser.parse_args()
    if safe(args.run_id) != args.run_id or args.run_id in (".", ".."):
        parser.error("Invalid run ID")
    if args.start and args.end and args.start >= args.end:
        parser.error("--start must precede --end")
    if not math.isfinite(args.gap_seconds) or args.gap_seconds <= 0:
        parser.error("--gap-seconds must be positive")
    source = ROOT / "data" / "runs" / args.run_id
    metadata_bytes = snapshot(source / "run.json")
    run = json.loads(metadata_bytes)
    data = snapshot(source / "samples.csv")
    header_bytes, header, all_rows, complete, trailing = read_rows(data)
    if run.get("id") != args.run_id:
        raise ValueError("Run metadata identity mismatch")
    output = ROOT / "data" / "exports" / "test-sets"
    output.mkdir(parents=True, exist_ok=True)
    active = not run.get("ended_at")
    generated = []
    groups = group_rows(all_rows)
    for group_index, (key, whole_rows) in enumerate(groups):
        fields = dict(zip(GROUP_FIELDS, key))
        if args.revision is not None and fields["target_revision"] != str(args.revision):
            continue
        rows = [r for r in whole_rows if (not args.start or r[3] >= args.start) and (not args.end or r[3] < args.end)]
        if not rows:
            continue
        raw = header_bytes + b"".join(row[2] for row in rows)
        epochs = algorithm_epochs(rows, run.get("algorithm_history", []))
        state = "active_snapshot" if active and group_index == len(groups)-1 else "completed_segment"
        cut = len(rows) != len(whole_rows)
        identity = dict(version=VERSION, tool_sha256=digest(Path(__file__).read_bytes()), raw_sha256=digest(raw),
                        state=state, detail=args.detail, gap_seconds=args.gap_seconds, epochs=epochs, cut=cut)
        bundle_hash = digest(json_bytes(identity))
        name = f"{args.run_id}__r{safe(fields['target_revision'])}__g{group_index:03d}__T{safe(fields['temperature_target'])}_H{safe(fields['humidity_target'])}__{bundle_hash[:12]}"
        destination = output / name
        if (destination / "metadata.json").exists():
            generated.append(dict(group=name, result="unchanged", rows=len(rows))); continue
        meta = dict(export_schema=VERSION, run_id=args.run_id, target_revision=fields["target_revision"],
                    targets=dict(temperature=fields["temperature_target"], humidity=fields["humidity_target"]),
                    control_mode=fields["control_mode"], control_engine=fields["control_engine"],
                    grouping=fields, row_count=len(rows), source_first_row=rows[0][0], source_last_row=rows[-1][0],
                    start=times(rows[0][1]["timestamp"]), end=times(rows[-1][1]["timestamp"]),
                    state=state, cropped=cut, requested_start=args.start.isoformat() if args.start else None,
                    requested_end_exclusive=args.end.isoformat() if args.end else None,
                    algorithm_epochs=epochs, segment_sha256=digest(raw), bundle_sha256=bundle_hash,
                    exported_at_utc=datetime.now(timezone.utc).isoformat(),
                    source=dict(path=str(source), samples_complete_sha256=digest(complete),
                                samples_snapshot_sha256=digest(data), run_json_sha256=digest(metadata_bytes),
                                complete_rows=len(all_rows), ignored_trailing_bytes=trailing,
                                recorded_sample_count=run.get("samples"), status=run.get("status"),
                                ended_at=run.get("ended_at")),
                    plotting=dict(unfiltered=True, smoothing=False, gap_seconds=args.gap_seconds,
                                  temperature_scale=[15, 72], humidity_scale=[0, 100], detail=args.detail),
                    interpretation="Whole target trajectory includes approach, transients and hold; no steady-state classification. Algorithm epochs follow actual CSV rows. Source metadata and CSV are separate read-only snapshots.")
        temporary = Path(tempfile.mkdtemp(prefix=".export-", dir=output))
        try:
            (temporary / "raw.csv").write_bytes(raw)
            plot_group(temporary, rows, meta, args.detail, args.gap_seconds)
            (temporary / "metadata.json").write_bytes(json_bytes(meta))
            os.replace(temporary, destination)
        finally:
            if temporary.exists():
                shutil.rmtree(temporary)
        generated.append(dict(group=name, result="created", rows=len(rows)))
    if not generated:
        raise ValueError("No complete samples match this selection")
    indexes = write_index(output)
    print(json.dumps(dict(run_id=args.run_id, source_rows=len(all_rows), exported_rows=sum(x["rows"] for x in generated),
                          ignored_trailing_bytes=trailing, groups=generated, indexes=[str(p) for p in indexes]), indent=2))


if __name__ == "__main__":
    main()
