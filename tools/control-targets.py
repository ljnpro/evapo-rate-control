"""Read status or send one explicit local experiment command.

Examples: --status; --humidity 70; --stop; --clear-stop-lock;
--start --temperature 40 --humidity 70 (Hold / Software).
No serial connection, direct channel commands, or automatic restarts.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import csv
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sys
import time
import uuid

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "app"))
from control_commands import (COMMAND_TTL_S, TERMINAL_STATUSES, TargetCommandError,
                              atomic_json, plain_command_id, utc_now, utc_seconds, validate_command)


STATUS_READ_DELAYS_S = (.05, .1, .2)
STATUS_GUARD_FIELDS = (
    "schema", "interface", "instance_id", "pid", "run_id", "metadata_path",
    "target_revision", "targets", "stop_intent_revision", "stop_locked",
    "recording", "control_running", "connected", "operation",
    "stop_confirmed", "readback_verified", "supported_actions",
)


def read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None


def brief_run(metadata):
    targets = metadata.get("setpoints", [None] * 4)
    return dict(run_id=metadata.get("id"), target_revision=metadata.get("target_revision"),
                targets=dict(temperature=targets[0], humidity=targets[2]),
                control_algorithm=metadata.get("control_algorithm"),
                saved_status=metadata.get("status"), last_sample_at=metadata.get("last_sample_at"))


def fresh_csv_time(path):
    """Only a complete recent sample demonstrates an old saved run is live."""
    try:
        with Path(path).open("rb") as stream:
            stream.seek(0, 2)
            size = stream.tell()
            stream.seek(max(0, size - 8192))
            tail = stream.read()
        lines = tail.splitlines()
        if tail and not tail.endswith((b"\n", b"\r")):
            lines = lines[:-1]
        timestamp = next(csv.reader([lines[-1].decode("utf-8-sig")]))[0]
        parsed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        return parsed.timestamp() if parsed.tzinfo is not None else None
    except (OSError, ValueError, IndexError, UnicodeError, csv.Error):
        return None


def read_status(data_dir):
    data = Path(data_dir)
    status_path = data / "control-targets-status.json"
    last_error = None
    active_seen = False
    for attempt in range(len(STATUS_READ_DELAYS_S) + 1):
        reading_path = status_path
        try:
            # Critical discovery reads retain their real exception. A single
            # Windows access/replacement failure must not become an immediate
            # false loss of the active experiment.
            status = json.loads(status_path.read_text(encoding="utf-8"))
            _require_fresh_status(status)
            active_seen = active_seen or bool(status.get("run_id"))
            saved_run = None
            if status.get("run_id"):
                if not isinstance(status.get("metadata_path"), str) or not status["metadata_path"]:
                    raise ValueError("Active run metadata_path is missing")
                reading_path = Path(status["metadata_path"])
                metadata = json.loads(reading_path.read_text(encoding="utf-8"))
                if not isinstance(metadata, dict) or metadata.get("id") != status["run_id"]:
                    raise ValueError(f"Active run metadata id does not match {status['run_id']}")
                saved_run = brief_run(metadata)

            # A retry may overlap Stop, a target edit, a new run/instance, or
            # storage recovery. Re-read and validate all command guards; never
            # return an old permissive snapshot after those fields changed.
            reading_path = status_path
            latest = json.loads(status_path.read_text(encoding="utf-8"))
            age = _require_fresh_status(latest)
            if any(latest.get(key) != status.get(key) for key in STATUS_GUARD_FIELDS):
                raise ValueError("Local command guards changed while reading status; refresh required")
            result = dict(latest, interface_available=True, discovery_age_s=round(age, 3))
            if saved_run is not None:
                result["saved_run"] = saved_run
            result["last_command"] = read_json(data / "control-targets-result.json")
            return result
        except (OSError, ValueError, UnicodeError, TypeError, IndexError) as exc:
            last_error = dict(path=str(reading_path), exception=type(exc).__name__, message=str(exc))
            if attempt < len(STATUS_READ_DELAYS_S):
                time.sleep(STATUS_READ_DELAYS_S[attempt])
    if active_seen:
        detail = f"{last_error['path']}: {last_error['exception']}: {last_error['message']}"
        raise TargetCommandError(
            f"Active run metadata/status is unavailable after bounded read retries ({detail}); no command was sent")
    # Read-only fallback for the previously installed version. Ancient files
    # accidentally left recording after a crash do not block current discovery.
    candidates = []
    for path in data.glob("*/run.json"):
        metadata = read_json(path)
        if not isinstance(metadata, dict) or metadata.get("status") != "recording":
            continue
        sampled_at = fresh_csv_time(path.parent / "samples.csv")
        if sampled_at is not None and -2 <= time.time() - sampled_at <= COMMAND_TTL_S:
            candidates.append((sampled_at, metadata))
    if len(candidates) > 1:
        raise TargetCommandError("Multiple experiments have fresh samples; active run is ambiguous")
    result = dict(schema=1, interface_available=False, recording=bool(candidates),
                  last_command=read_json(data / "control-targets-result.json"))
    if last_error is not None:
        result["discovery_read_error"] = last_error
    if candidates:
        result.update(brief_run(candidates[0][1]))
    result["message"] = "Local command interface is unavailable or stale; status only, no command sent."
    return result


def _require_fresh_status(status):
    if not isinstance(status, dict) or status.get("schema") != 1 or status.get("interface") != "local-targets-v1":
        raise ValueError("Local command status schema/interface is unavailable")
    age = time.time() - utc_seconds(status.get("updated_at"))
    if not -2 <= age <= 10:
        raise ValueError("Local command status is stale or its clock is in the future")
    return age


@contextmanager
def client_lock(data_dir):
    """OS releases this advisory lock even when a client process crashes."""
    path = Path(data_dir) / ".control-targets-client.lock"
    with path.open("a+b") as stream:
        if stream.tell() == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        try:
            if sys.platform == "win32":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise TargetCommandError("Another target command client is still waiting for acknowledgement") from exc
        try:
            yield
        finally:
            stream.seek(0)
            if sys.platform == "win32":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def receipt_for(data, command_id):
    if not plain_command_id(command_id):
        return None
    # The immutable outcome for this ID outranks the rolling ACK file: a later
    # blocked replay may legitimately put a rejection in the latter without
    # changing the fact that the original command was already applied.
    for path in (data / "control_commands" / "receipts" / f"{command_id}.json", data / "control-targets-result.json"):
        result = read_json(path)
        if isinstance(result, dict) and result.get("command_id") == command_id and result.get("status") in TERMINAL_STATUSES:
            return result
    return None


def submit(data_dir, targets=None, *, action="apply_targets", run_id=None, revision=None, wait_s=15.):
    data = Path(data_dir).resolve()
    with client_lock(data):
        status = read_status(data)
        if not status.get("interface_available"):
            raise TargetCommandError("A fresh local command interface is required")
        if action == "apply_targets":
            if (not status.get("recording") or not status.get("control_running") or not status.get("connected")
                    or status.get("stop_locked") or status.get("operation") != "experiment"):
                raise TargetCommandError("A live, unlocked experiment with the local command interface is required")
        elif action not in status.get("supported_actions", []):
            raise TargetCommandError("This installed application does not support the requested command")
        elif action in ("clear_stop_lock", "start"):
            if not status.get("connected") or status.get("recording"):
                raise TargetCommandError("A connected, stopped controller is required")
            if action == "start" and (status.get("stop_locked") or status.get("control_running")):
                raise TargetCommandError("Clear the stop lock explicitly before Start")
        elif action == "stop" and not status.get("run_id"):
            raise TargetCommandError("There is no current run to stop")
        if run_id is not None and run_id != status.get("run_id"):
            raise TargetCommandError("Requested run_id does not match the active run")
        if revision is not None and revision != status.get("target_revision"):
            raise TargetCommandError("Requested revision no longer matches the active targets")
        prior = read_json(data / "control-targets.json")
        if isinstance(prior, dict) and plain_command_id(prior.get("command_id")) and receipt_for(data, prior["command_id"]) is None:
            try:
                age = time.time() - utc_seconds(prior.get("created_at"))
            except ValueError:
                age = float("inf")
            if age < COMMAND_TTL_S:
                raise TargetCommandError("A previous command is still pending; inspect its receipt before submitting another")
        command = dict(schema=1, command_id=uuid.uuid4().hex, action=action, created_at=utc_now())
        if action == "apply_targets":
            command.update(run_id=status["run_id"], expected_target_revision=status["target_revision"], targets=targets)
        else:
            command["instance_id"] = status["instance_id"]
            if action == "stop":
                command["run_id"] = status["run_id"]
            else:
                command["expected_stop_intent_revision"] = status["stop_intent_revision"]
            if action == "quit":
                command.update(run_id=status.get("run_id"), expected_target_revision=status.get("target_revision"))
            if action == "start":
                command.update(targets=targets, control_mode="hold", control_engine="software")
        validate_command(command)
        atomic_json(data / "control-targets.json", command)
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            result = receipt_for(data, command["command_id"])
            if result is not None:
                return result
            time.sleep(.1)
        return dict(ok=False, status="pending", command_id=command["command_id"],
                    action=action, run_id=command.get("run_id"), expected_target_revision=command.get("expected_target_revision"),
                    message="Acknowledgement timed out. Do not blindly resend; inspect --status and the command receipt.",
                    receipt_path=str(data / "control_commands" / "receipts" / f"{command['command_id']}.json"))


def target_value(text):
    if text.lower() in ("off", "none", "null"):
        return None
    try:
        value = float(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Use a number or 'off'") from exc
    if not math.isfinite(value):
        raise argparse.ArgumentTypeError("Target must be finite")
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=PROJECT / "data" / "runs")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--status", action="store_true", help="Read status only; never writes a command")
    actions.add_argument("--clear-stop-lock", action="store_true", help="Clear the lock after fresh all-off readback; does not start")
    actions.add_argument("--start", action="store_true", help="Start a new Hold / Software experiment with explicit targets")
    actions.add_argument("--stop", action="store_true", help="Stop the current run and save normally")
    actions.add_argument("--quit", action="store_true", help="Request guarded native normal exit; never kills a process or clears Stop")
    parser.add_argument("--temperature", type=target_value, default=argparse.SUPPRESS, help="Temperature target, or off; omit to preserve")
    parser.add_argument("--humidity", type=target_value, default=argparse.SUPPRESS, help="Humidity target, or off; omit to preserve")
    parser.add_argument("--run-id", help="Additional exact active-run guard")
    parser.add_argument("--revision", type=int, help="Additional exact target-revision guard")
    parser.add_argument("--wait", type=float, default=15., help="Acknowledgement timeout, 1–30 seconds")
    args = parser.parse_args(argv)
    targets = {key: getattr(args, key) for key in ("temperature", "humidity") if hasattr(args, key)}
    action = "quit" if args.quit else "clear_stop_lock" if args.clear_stop_lock else "start" if args.start else "stop" if args.stop else "apply_targets"
    if (args.status or args.clear_stop_lock or args.stop or args.quit) and targets:
        parser.error("Targets are only accepted with --start or an ordinary target edit")
    if not (args.status or args.clear_stop_lock or args.stop or args.quit) and not targets:
        parser.error("Supply at least one target for Start or Apply")
    if args.start and not any(value is not None for value in targets.values()):
        parser.error("Start needs at least one enabled target")
    if not math.isfinite(args.wait) or not 1 <= args.wait <= 30:
        parser.error("--wait must be between 1 and 30 seconds")
    try:
        result = read_status(args.data_dir) if args.status else submit(args.data_dir, targets,
                    action=action, run_id=args.run_id, revision=args.revision, wait_s=args.wait)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2))
        return 0 if args.status or result.get("ok") else 3 if result.get("status") == "pending" else 2
    except (OSError, ValueError) as exc:
        print(json.dumps(dict(ok=False, status="rejected", message=str(exc)), ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
