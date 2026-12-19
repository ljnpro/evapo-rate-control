"""Explicit local experiment commands; no serial connection or network API."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import tempfile
import time
import uuid


COMMAND_TTL_S = 30.
MAX_COMMAND_BYTES = 8192
TERMINAL_STATUSES = {"applied", "noop", "rejected"}
ACTIONS = {"apply_targets", "clear_stop_lock", "start", "stop", "quit"}


class TargetCommandError(ValueError):
    pass


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def utc_seconds(value):
    if not isinstance(value, str):
        raise TargetCommandError("created_at must be an explicit UTC timestamp")
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise TargetCommandError("created_at must be an explicit UTC timestamp") from exc
    if stamp.tzinfo is None or stamp.utcoffset().total_seconds() != 0:
        raise TargetCommandError("created_at must be an explicit UTC timestamp")
    return stamp.timestamp()


def plain_command_id(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", value) is not None


def validate_command(command, *, now_s=None):
    fields = {"schema", "command_id", "action", "created_at"}
    if not isinstance(command, dict) or command.get("action") not in ACTIONS:
        raise TargetCommandError("Unsupported local command action")
    action = command["action"]
    if action == "apply_targets":
        fields |= {"run_id", "expected_target_revision", "targets"}
    else:
        fields.add("instance_id")
        if action == "stop":
            fields.add("run_id")
        else:
            fields.add("expected_stop_intent_revision")
        if action == "quit":
            fields |= {"run_id", "expected_target_revision"}
        if action == "start":
            fields |= {"targets", "control_mode", "control_engine"}
    if set(command) != fields:
        raise TargetCommandError("Local command fields are missing or unsupported")
    if type(command["schema"]) is not int or command["schema"] != 1:
        raise TargetCommandError("Target command schema must be 1")
    if not plain_command_id(command["command_id"]):
        raise TargetCommandError("command_id must be a unique plain identifier")
    if "run_id" in command and not (action == "quit" and command["run_id"] is None):
        if not isinstance(command["run_id"], str) or not re.fullmatch(r"[0-9]{8}-[0-9]{6}-[a-f0-9]{6}", command["run_id"]):
            raise TargetCommandError("An exact active run_id is required")
    for name in ("expected_target_revision", "expected_stop_intent_revision"):
        if name in command and not (action == "quit" and name == "expected_target_revision" and command[name] is None) and (type(command[name]) is not int or command[name] < 0):
            raise TargetCommandError(f"{name} must be a nonnegative integer")
    if "instance_id" in command and (not isinstance(command["instance_id"], str)
            or re.fullmatch(r"[a-f0-9]{32}", command["instance_id"]) is None):
        raise TargetCommandError("An exact application instance_id is required")
    age = (time.time() if now_s is None else now_s) - utc_seconds(command["created_at"])
    if age < -2. or age > COMMAND_TTL_S:
        raise TargetCommandError("Target command expired or its clock is in the future")
    if action == "start" and (command["control_mode"] != "hold" or command["control_engine"] != "software"):
        raise TargetCommandError("Local Start uses Hold mode with Software feedback")
    if "targets" not in command:
        return command
    targets = command["targets"]
    if not isinstance(targets, dict) or not targets or set(targets) - {"temperature", "humidity"}:
        raise TargetCommandError("Provide temperature and/or humidity only")
    for value in targets.values():
        if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)):
            raise TargetCommandError("Targets must be finite numbers or null")
    return command


def atomic_json(path, value):
    """CLI-side atomic publication; replacement never exposes half a command."""
    path = Path(path)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                prefix="." + path.name + ".", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        for attempt in range(5):
            try:
                os.replace(temporary, path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(.02 * 2 ** attempt)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def accepted_state(dashboard):
    run = dashboard.run or {}
    values = run.get("setpoints", [None] * 4)
    return dict(run_id=run.get("id"), target_revision=run.get("target_revision"),
                targets=dict(temperature=values[0], humidity=values[2]),
                recording=bool(dashboard.recording), control_running=bool(dashboard.control_owned),
                stop_locked=dashboard.emergency.is_set(),
                stop_intent_revision=dashboard.stop_intent_revision,
                stop_confirmed=bool(dashboard.stop_confirmed),
                readback_verified=bool(dashboard.readback_verified))


class TargetCommandInbox:
    def __init__(self, data_dir, write_json=atomic_json):
        self.data_dir = Path(data_dir)
        self.request_path = self.data_dir / "control-targets.json"
        self.result_path = self.data_dir / "control-targets-result.json"
        self.receipts = self.data_dir / "control_commands" / "receipts"
        self.status_path = self.data_dir / "control-targets-status.json"
        self.write_json = write_json
        self.seen = set()
        self.last_result = None
        self.instance_id = uuid.uuid4().hex
        self.started_at = time.time()
        # Requests already lying on disk when a process starts are never
        # executed, even if their timestamp happens to be fresh.
        try:
            stat = self.request_path.stat()
            self.signature = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            self.signature = None

    def publish_status(self, dashboard):
        state = accepted_state(dashboard)
        run = dashboard.run or {}
        state.update(schema=1, interface="local-targets-v1", instance_id=self.instance_id,
                     supported_actions=sorted(ACTIONS if callable(getattr(dashboard, "normal_quit_handler", None)) else ACTIONS - {"quit"}),
                     updated_at=utc_now(), pid=os.getpid(), connected=bool(dashboard.connected),
                     operation=run.get("operation", "experiment"),
                     last_sample_at=run.get("last_sample_at"),
                     metadata_path=str((dashboard._run_directory(run["id"]) / "run.json").resolve()) if run else None)
        try:
            self.write_json(self.status_path, state)
        except OSError:
            # This discovery aid must not turn a logging problem into a stop.
            pass

    def _ack(self, dashboard, command_id, status, *, message=None, receipt=True, require_receipt=False, outcome=None):
        result = dict(schema=1, command_id=command_id, status=status,
                      ok=status in ("applied", "noop"), processed_at=utc_now(),
                      instance_id=self.instance_id, **accepted_state(dashboard))
        if message:
            result["message"] = message
        if outcome is not None:
            result["outcome"] = outcome
        self.last_result = result
        # The per-command receipt is the durable fallback if the fixed ACK
        # filename is held open by an external program. Never replay on timeout.
        if receipt and plain_command_id(command_id):
            try:
                self.write_json(self.receipts / f"{command_id}.json", result)
            except OSError as exc:
                if require_receipt:
                    raise
                dashboard.event("warning", f"Target command result receipt is pending: {exc}")
        try:
            self.write_json(self.result_path, result)
        except OSError as exc:
            dashboard.event("warning", f"Target command acknowledgement is unavailable; inspect its receipt or target history: {exc}")
        self.publish_status(dashboard)
        return result

    def poll(self, dashboard):
        """Caller holds Dashboard.operations; only existing guarded paths act."""
        command_id, claimed = None, False
        try:
            try:
                stat = self.request_path.stat()
            except FileNotFoundError:
                return
            signature = (stat.st_mtime_ns, stat.st_size)
            if signature == self.signature:
                return
            self.signature = signature
            if stat.st_size > MAX_COMMAND_BYTES:
                raise TargetCommandError("Target command is too large")
            command = json.loads(self.request_path.read_text(encoding="utf-8"))
            candidate_id = command.get("command_id") if isinstance(command, dict) else None
            command_id = candidate_id if plain_command_id(candidate_id) else None
            if command_id is not None:
                receipt_path = self.receipts / f"{command_id}.json"
                if command_id in self.seen or receipt_path.exists():
                    return self._ack(dashboard, command_id, "rejected", message="Command ID already consumed; replay blocked", receipt=False)
                self.seen.add(command_id)
                self.receipts.mkdir(parents=True, exist_ok=True)
                self.write_json(receipt_path, dict(schema=1, command_id=command_id, status="received",
                    received_at=utc_now(), instance_id=self.instance_id, request=command))
                claimed = True
            validate_command(command)
            if utc_seconds(command["created_at"]) < self.started_at - .001:
                raise TargetCommandError("Target command predates this application instance")
            if dashboard.done.is_set():
                raise TargetCommandError("Application is closing")
            if command["action"] != "apply_targets":
                return self._lifecycle(dashboard, command)
            run = dashboard.run
            if (not dashboard.recording or not dashboard.control_owned or not dashboard.connected or run is None
                    or run.get("operation", "experiment") != "experiment" or dashboard.emergency.is_set()
                    or dashboard.pending_stops or dashboard._stopping):
                raise TargetCommandError("An active, unlocked experiment is required")
            if run["id"] != command["run_id"]:
                raise TargetCommandError("Command run_id does not match the active experiment")
            if run.get("target_revision") != command["expected_target_revision"]:
                raise TargetCommandError("Target revision changed; read the current targets before retrying")
            values = list(run["setpoints"])
            for name, offset in (("temperature", 0), ("humidity", 2)):
                if name in command["targets"]:
                    values[offset:offset + 2] = [command["targets"][name]] * 2
            result = dashboard.update_targets(dict(setpoints=values, _local_command_id=command_id))
            rejected = result.get("target_update_rejected")
            if rejected:
                return self._ack(dashboard, command_id, "rejected", message=rejected)
            status = "noop" if result.get("target_update_noop") else "applied"
            dashboard.event("info", f"Local target command {command_id} {status}; revision {dashboard.run['target_revision']}.")
            return self._ack(dashboard, command_id, status)
        except Exception as exc:
            # Malformed/stale/replayed commands and storage failure never become
            # sampling faults. A genuine hardware error inside update_targets
            # still retains that transaction's existing protective behavior.
            dashboard.event("warning", f"Local target command rejected: {exc}")
            return self._ack(dashboard, command_id, "rejected", message=str(exc), receipt=claimed)

    def _lifecycle(self, dashboard, command):
        action, command_id = command["action"], command["command_id"]
        if command["instance_id"] != self.instance_id:
            raise TargetCommandError("Command instance_id does not match this application")
        if action == "quit":
            self.guard_quit(dashboard, command)
            handler = getattr(dashboard, "normal_quit_handler", None)
            if not callable(handler):
                raise TargetCommandError("Native normal quit is unavailable")
            # Only an immutable command is queued to Qt; no close or blocking
            # native operation runs under the polling/serial locks.
            queued = self._ack(dashboard, command_id, "queued", message="Normal quit queued; inspect the terminal receipt")
            try:
                handler(dict(command))
            except Exception as exc:
                return self._ack(dashboard, command_id, "rejected", message=f"Native quit dispatch failed: {exc}")
            return queued  # Never overwrite a fast terminal receipt after dispatch.
        with dashboard.lock:
            if dashboard.pending_stops or dashboard._stopping:
                raise TargetCommandError("Stop is still pending")
            if action in ("clear_stop_lock", "start"):
                if dashboard.stop_intent_revision != command["expected_stop_intent_revision"]:
                    raise TargetCommandError("A newer stop request superseded this command")
                if dashboard.recording or (action == "start" and dashboard.control_owned):
                    raise TargetCommandError("Stop the active run before clearing the lock or starting")
        if action == "clear_stop_lock":
            # The entry-point check closes the race between this dispatch and
            # a GUI Stop; its existing readback-time check closes the I/O race.
            dashboard.override_stop_lock(expected_stop_intent_revision=command["expected_stop_intent_revision"])
        elif action == "start":
            targets = command["targets"]
            values = [targets.get("temperature")] * 2 + [targets.get("humidity")] * 2
            dashboard.start(dict(setpoints=values, control_mode="hold", control_engine="software",
                _expected_stop_intent_revision=command["expected_stop_intent_revision"],
                _local_command_id=command_id))
        elif action == "stop":
            run = dashboard.run
            if run is None or run["id"] != command["run_id"]:
                raise TargetCommandError("Command run_id does not match the current experiment")
            if run.get("operation", "experiment") != "experiment":
                raise TargetCommandError("Local lifecycle commands control experiments only")
            dashboard.stop(False)
            if not dashboard.stop_confirmed:
                return self._ack(dashboard, command_id, "rejected", message="Stop requested; all-output shutdown is not yet confirmed")
            try:
                dashboard.ensure_run_saved(run["id"])
            except OSError as exc:
                return self._ack(dashboard, command_id, "rejected", message=f"Outputs are off; recording is not fully saved: {exc}",
                    outcome=dict(off_confirmed=True, recording_saved=False))
            warning = getattr(dashboard, "profile_restore_warning", None)
            return self._ack(dashboard, command_id, "rejected" if warning else "applied",
                message=str(warning) if warning else "Stop & Save completed; stop lock remains set",
                outcome=dict(off_confirmed=True, recording_saved=True, restoration_warning=warning))
        dashboard.event("info", f"Local {action} command {command_id} applied.")
        return self._ack(dashboard, command_id, "applied")

    def guard_quit(self, dashboard, command):
        """Checked again on the Qt owner thread before latching close intent."""
        validate_command(command)  # A queued GUI delivery cannot outlive its TTL.
        if command["instance_id"] != self.instance_id:
            raise TargetCommandError("Quit belongs to another application instance")
        with dashboard.lock:
            run = dashboard.run or {}
            if (dashboard.done.is_set() or dashboard.pending_stops or dashboard._stopping
                    or dashboard.stop_intent_revision != command["expected_stop_intent_revision"]
                    or run.get("id") != command["run_id"]
                    or run.get("target_revision") != command["expected_target_revision"]):
                raise TargetCommandError("Quit state changed; read status before a new explicit request")
