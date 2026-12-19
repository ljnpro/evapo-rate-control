"""Native Qt Quick desktop application. No browser, WebView, or HTTP server."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import csv
import hashlib
import io
import json
import logging
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import threading

APP_ROOT = Path(__file__).resolve().parent
if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(APP_ROOT / "qt_vendor"))
sys.path.insert(0, str(APP_ROOT / "vendor"))

from PySide6.QtCore import QDateTime, QEvent, QObject, Property, QLockFile, QTimeZone, QTimer, Qt, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices, QFontDatabase, QIcon
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuickControls2 import QQuickStyle
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from server import Dashboard
from archive_plot_view import ArchivePlots
from run_artifacts import completed_run
from operator_export import operator_csv


EASTERN_TIME_ZONE = QTimeZone(b"America/New_York")


def eastern_clock(milliseconds: float, with_seconds: bool = True) -> str:
    """Format an instant in New York, independently of Windows' local zone.

    Qt's native time-zone database handles DST and its abbreviation distinguishes
    the two occurrences of an hour when clocks fall back. Stored UTC is untouched.
    """
    if not math.isfinite(milliseconds) or not EASTERN_TIME_ZONE.isValid():
        return "—"
    stamp = QDateTime.fromMSecsSinceEpoch(int(milliseconds), EASTERN_TIME_ZONE)
    return stamp.toString("HH:mm:ss t" if with_seconds else "HH:mm t") if stamp.isValid() else "—"


def eastern_date_time(iso: str) -> str:
    stamp = QDateTime.fromString(iso, Qt.DateFormat.ISODateWithMs)
    if not stamp.isValid() or not EASTERN_TIME_ZONE.isValid():
        return "—"
    return stamp.toTimeZone(EASTERN_TIME_ZONE).toString("yyyy-MM-dd HH:mm t")


def eastern_export_name(run_id: str, kind: str, started_at: str | None) -> str:
    stamp = QDateTime.fromString(started_at or "", Qt.DateFormat.ISODateWithMs)
    if not stamp.isValid() or not EASTERN_TIME_ZONE.isValid():
        return f"{run_id}.{kind}"
    local = stamp.toTimeZone(EASTERN_TIME_ZONE).toString("yyyyMMdd-HHmmss-t")
    return f"Evapo-Rate_{local}-{run_id.rsplit('-', 1)[-1]}.{kind}"


class EasternLogFormatter(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        stamp = QDateTime.fromMSecsSinceEpoch(round(record.created * 1000), EASTERN_TIME_ZONE)
        return stamp.toString("yyyy-MM-dd HH:mm:ss.zzz t")


def project_directory() -> Path:
    if not getattr(sys, "frozen", False):
        return APP_ROOT.parent
    exe_dir = Path(sys.executable).resolve().parent
    for candidate in (exe_dir, *list(exe_dir.parents)[:4]):
        if (candidate / "app" / "server.py").is_file():
            return candidate
    return exe_dir


def storage_paths(directory, *, preview):
    """Return the run and log directories without putting demo data in a live archive."""
    project = project_directory()
    if sys.platform == "darwin":
        user_data = Path.home() / "Library" / "Application Support"
    else:
        user_data = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    if preview:
        base = user_data / "Evapo Rate" / "Demo"
    elif getattr(sys, "frozen", False) and project == Path(sys.executable).resolve().parent:
        base = user_data / "Evapo Rate" / "Control"
    else:
        base = project / "data"
    runs = directory.resolve() if directory is not None else base / "runs"
    logs = runs.parent / "logs" if directory is not None and preview else base / "logs"
    return runs, logs


def atomic_export(destination: Path, content: bytes) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".kcm-export-", delete=False) as output:
            temporary = Path(output.name)
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def target_draft(temperature: str, humidity: str) -> dict:
    """Blank fields disable a pair; preserve numeric zero as a target."""
    try:
        values = [float(text.strip().replace(",", ".")) if text.strip() else None
                  for text in (temperature, humidity)]
    except ValueError as exc:
        raise ValueError("Enter a valid target or leave the field blank") from exc
    if any(value is not None and not math.isfinite(value) for value in values):
        raise ValueError("Targets must be finite numbers")
    return {"setpoints": [values[0], values[0], values[1], values[1]],
            "bindings": {"temperature": True, "humidity": True}}


# Both engines run the same optimized profile; only the feedback differs.
# The backend's internal "legacy" engine is never selectable from this host.
CONTROL_ENGINES = {"classic": "Classic", "software": "Software"}
DEFAULT_CONTROL_ENGINE = "software"


def cooling_request(temperature: str) -> dict:
    """Standalone cooling target, validated like an experiment target."""
    value = target_draft(temperature, "")["setpoints"][0]
    if value is None:
        raise ValueError("Enter a cooling target")
    return {"temperature": value}


def start_request(temperature: str, humidity: str, mode: str, engine: str) -> dict:
    """A complete Start request with an explicit Classic/Software engine."""
    if engine not in CONTROL_ENGINES:
        raise ValueError("Choose Classic or Software feedback")
    data = target_draft(temperature, humidity)
    data.update(control_mode=mode, control_engine=engine)
    return data


# Human-readable export columns. Raw keys stay the source of truth; any key
# not listed (or whose label would collide) is exported under its raw name.
CHANNEL_NAMES = ("Cooling", "Heating", "Dehumidifying", "Humidifying")
DIAGNOSTIC_LABELS = {
    "duty": "Duty", "rate_per_s": "Rate_{unit}_per_s", "predicted_pv": "Predicted_Feedback_{unit}",
    "filtered_pv": "Filtered_Feedback_{unit}", "integral": "Integral", "decision": "Decision",
    "on_dwell_s": "On_Dwell_s", "off_dwell_s": "Off_Dwell_s", "gain_prior": "Gain_Prior",
    "gain_estimate": "Gain_Estimate", "response_status": "Response_Status",
    "response_samples": "Response_Samples", "feedback_basis": "Feedback_Basis",
    "feedback_channel": "Feedback_Channel", "feedback_pv": "Feedback_PV_{unit}",
    "feedback_conflict": "Feedback_Conflict", "feedback_selection_reason": "Feedback_Selection_Reason",
    # Local controller limit vs no reported output: classification, not contact feedback.
    "output_block_reason": "Output_Block_Reason", "authority_limited": "Authority_Limited",
    "authority_margin": "Authority_Margin_{unit}", "local_output_pv": "Local_Output_PV_{unit}",
    "local_operating_sp": "Local_Operating_SP_{unit}", "local_hysteresis": "Local_HY_{unit}",
    "identification_allowed": "Identification_Allowed", "identification_gate_reason": "Identification_Gate_Reason",
    # The humidity learning gate also watches temperature, so these stay in C.
    "temperature_trend_per_s": "Temperature_Trend_C_per_s", "temperature_trend_span_s": "Temperature_Trend_Span_s",
}


def export_header_labels() -> dict:
    header = {"timestamp": "Timestamp_UTC", "elapsed_s": "Elapsed_s", "mode": "Mode", "valid": "Sample_Valid", "temperature_phase": "Temperature_Phase", "humidity_phase": "Humidity_Phase", "temperature_buffer_s": "Temperature_Buffer_s", "humidity_buffer_s": "Humidity_Buffer_s"}
    header.update(temperature_enabled="Temperature_Control_Enabled", humidity_enabled="Humidity_Control_Enabled")
    header.update(control_mode="Control_Mode", target_revision="Target_Revision", operation="Operation",
                  compressor_restart_remaining_s="Compressor_Restart_Remaining_s")
    header.update(timestamp_eastern="Timestamp_Eastern", time_zone="Time_Zone", control_engine="Control_Engine",
                  control_algorithm="Control_Algorithm", sample_interval_s="Sample_Interval_s")
    for pair, label, unit in (("temperature", "Temperature", "C"), ("humidity", "Humidity", "pctRH")):
        header[f"{pair}_target"] = f"{label}_Target_{unit}"
        header[f"{pair}_reached"] = f"{label}_Reached"
        header[f"{pair}_mean"] = f"{label}_Mean_{unit}"
        header[f"{pair}_difference"] = f"{label}_Sensor_Gap_{unit}"
        header[f"{pair}_difference_warning"] = f"{label}_Sensor_Gap_Warning"
        header[f"{pair}_valid"] = f"{label}_Readings_Valid"
        for field, text in DIAGNOSTIC_LABELS.items():
            header[f"{pair}_{field}"] = f"{label}_{text.format(unit=unit)}"
    for i, name in enumerate(CHANNEL_NAMES, 1):
        unit = "C" if i < 3 else "pctRH"
        header[f"pv{i}"] = f"CH{i}_{name}_PV_{unit}"
        # The controller's actual operating SP, not the logical target.
        header[f"sp{i}"] = f"CH{i}_{name}_Device_SP_{unit}"
        header[f"hy{i}"] = f"CH{i}_{name}_Device_HY_{unit}"
        header[f"output{i}"] = f"CH{i}_{name}_Output_pct"
        header[f"disabled{i}"] = f"CH{i}_{name}_Output_Disabled"
        # Software request versus controller-reported state; neither is contact feedback.
        header[f"commanded_on{i}"] = f"CH{i}_{name}_Commanded_On"
        header[f"reported_on{i}"] = f"CH{i}_{name}_Reported_On"
        header[f"sensor_valid{i}"] = f"CH{i}_{name}_Sensor_Valid"
    return header


def export_header(names: list) -> list:
    labels = export_header_labels()
    proposed = [labels.get(name, name) for name in names]
    counts = {label: proposed.count(label) for label in proposed}
    return [label if counts[label] == 1 else name for name, label in zip(names, proposed)]


def stop_notice(state: dict) -> tuple[str, bool]:
    """Notice for a confirmed-off Stop & Save; (message, still_pending).

    "Saved" only when the returned state shows no storage issue and nothing
    buffered; a dirty run record is reported by the backend as a storage warning.
    """
    off = "All four outputs are confirmed disabled."
    if state.get("storage_warning") or (state.get("storage_buffered_samples") or 0) > 0:
        return off + " Recording is not fully saved yet; it is kept and saving is retried.", True
    lost = state.get("storage_lost_samples") or 0
    if lost > 0:
        return off + f" Run saved; {lost} earlier samples could not be saved.", True
    return off + " Run saved.", False


# The QML view of the state. QML reads per sample only these fields (TrendChart
# and Main: time axis, validity/gaps, raw PVs for curves, cursor and trend,
# targets, enable flags, target revisions). The full state stays in Backend
# for native operations; exports read the stored recording, never this view.
UI_SAMPLE_FIELDS = ("timestamp", "valid", "pv1", "pv2", "pv3", "pv4", "target_revision",
                    "temperature_target", "humidity_target", "temperature_enabled", "humidity_enabled")
# A row without a pair target (old recordings) is plotted from that pair's SPs.
UI_LEGACY_TARGET_SP = {"temperature_target": ("sp1", "sp2"), "humidity_target": ("sp3", "sp4")}
# Sessions list (drawer) and the default export target.
UI_RUN_FIELDS = ("id", "status", "started_at", "ended_at", "samples", "mode", "storage_using_backup",
                 "control_mode", "control_engine", "operation")


def ui_sample(row: dict) -> dict:
    view = {key: row[key] for key in UI_SAMPLE_FIELDS if key in row}
    for target, setpoints in UI_LEGACY_TARGET_SP.items():
        if target not in row:
            view.update((key, row[key]) for key in setpoints if key in row)
    return view


def ui_state(state: dict) -> dict:
    """A projection for QML transport; never mutates `state`. Values are not
    rounded, smoothed or resampled: every kept field is the raw value."""
    view = dict(state)
    if isinstance(state.get("samples"), list):
        view["samples"] = [ui_sample(row) if isinstance(row, dict) else row for row in state["samples"]]
    if isinstance(state.get("runs"), list):
        view["runs"] = [{key: run[key] for key in UI_RUN_FIELDS if key in run} if isinstance(run, dict) else run
                        for run in state["runs"]]
    return view


def ui_state_json(state: dict) -> str:
    return json.dumps(ui_state(state), ensure_ascii=False, allow_nan=False)


EASTERN_COLUMN, UTC_COLUMN = "Time (ET)", "Time (UTC)"
_EXPLICIT_OFFSET = re.compile(r"(Z|[+-]\d{2}:?\d{2})$")


def explicit_instant(text: str) -> QDateTime | None:
    """A timestamp with its own UTC offset; never interpreted in the host zone."""
    text = (text or "").strip()
    if not _EXPLICIT_OFFSET.search(text):
        return None
    stamp = QDateTime.fromString(text, Qt.DateFormat.ISODateWithMs)
    return stamp if stamp.isValid() else None


def eastern_iso_export(utc_text: str) -> str:
    """America/New_York ISO time with its offset, so the repeated DST hour stays unambiguous."""
    stamp = explicit_instant(utc_text)
    if stamp is None or not EASTERN_TIME_ZONE.isValid():
        return ""
    return stamp.toTimeZone(EASTERN_TIME_ZONE).toString(Qt.DateFormat.ISODateWithMs)


def friendly_csv(text: str) -> bytes:
    """Excel-friendly copy: Time (ET) first, the recorded UTC instant second, then
    every original column and value in its original order. Old recordings get
    their Eastern time computed here and an added control_engine of "legacy";
    an invalid or offset-less instant gets no fabricated Eastern time."""
    rows = list(csv.reader(io.StringIO(text)))
    if not rows:
        raise ValueError("The recording has no CSV data.")
    names, width = rows[0], len(rows[0])
    utc_index = names.index("timestamp") if "timestamp" in names else None
    eastern_index = names.index("timestamp_eastern") if "timestamp_eastern" in names else None
    rest = [i for i in range(width) if i != utc_index]
    add_engine = "control_engine" not in names
    output = [[EASTERN_COLUMN, UTC_COLUMN] + export_header([names[i] for i in rest] + (["control_engine"] if add_engine else []))]
    for row in rows[1:]:
        cells = row + [""] * max(0, width - len(row))
        utc = cells[utc_index] if utc_index is not None else ""
        recorded = cells[eastern_index] if eastern_index is not None else ""
        eastern = recorded.strip() if explicit_instant(recorded) is not None else eastern_iso_export(utc)
        output.append([eastern, utc] + [cells[i] for i in rest] + (["legacy"] if add_engine else []) + row[width:])
    stream = io.StringIO(newline="")
    csv.writer(stream, lineterminator="\r\n").writerows(output)
    return stream.getvalue().encode("utf-8-sig")


class Backend(QObject):
    stateChanged = Signal()
    busyChanged = Signal()
    portsChanged = Signal()
    notice = Signal(str, bool)
    warningNotice = Signal(str)
    _completed = Signal(str, object, str)
    _commandQuitRequested = Signal(object)
    closeReady = Signal()
    recordingSaved = Signal(str)

    @Slot(float, bool, result=str)
    def formatEasternClock(self, milliseconds, with_seconds):
        return eastern_clock(milliseconds, with_seconds)

    @Slot(str, result=str)
    def formatEasternDateTime(self, iso):
        return eastern_date_time(iso)

    def __init__(self, dashboard: Dashboard, parent=None, *, allow_hardware=True, auto_connect=False):
        super().__init__(parent)
        self.dashboard = dashboard
        self.allow_hardware = allow_hardware
        self._state = "{}"
        self._cached = {}
        self._ports = "[]"
        self._active = 0
        self._poll_pending = False
        self._closing = False
        self._close_prompt_open = False
        self._closed = False
        self._command_quit = None
        self._commandQuitRequested.connect(self._request_command_quit)
        dashboard.normal_quit_handler = self._commandQuitRequested.emit
        self._auto_connect_enabled = bool(auto_connect and allow_hardware)
        self._export_dialogs = []
        self._decision_dialogs = []
        self._actions = ThreadPoolExecutor(max_workers=2, thread_name_prefix="kcm-action")
        self._urgent = ThreadPoolExecutor(max_workers=2, thread_name_prefix="kcm-stop")
        self._reads = ThreadPoolExecutor(max_workers=1, thread_name_prefix="kcm-state")
        self._completed.connect(self._finish)
        self._timer = QTimer(self)
        self._timer.setInterval(500)
        self._timer.timeout.connect(self.refresh_state)
        self._timer.start()
        self._reconnect_timer = QTimer(self)
        self._reconnect_timer.setInterval(3000)
        self._reconnect_timer.timeout.connect(self._retry_connection)
        self._reconnect_timer.start()
        if auto_connect:
            if not allow_hardware:
                raise ValueError("Automatic hardware connection is unavailable in preview mode.")
            if dashboard.controller:
                dashboard.controller.close()
            dashboard.controller = None
            dashboard.mode = "serial"
            dashboard.connected = False
            dashboard.channels = []
            dashboard.error = None
            self._submit("startup", lambda: dashboard.connect_and_stop({"port": "AUTO"}))
        self._sampling = threading.Thread(target=dashboard.loop, name="kcm-controller", daemon=True)
        self._sampling.start()
        self.refresh_state()
        self.refreshPorts()

    @Property(str, notify=stateChanged)
    def stateJson(self):
        return self._state

    @Property(bool, notify=busyChanged)
    def busy(self):
        return self._active > 0 or self._closing

    @Property(str, notify=portsChanged)
    def portsJson(self):
        return self._ports

    def _submit(self, name, function, *, urgent=False, background=False):
        if self._closed:
            return
        if not background:
            if self.busy and not urgent:
                self.notice.emit("Please wait for the current operation. Stop All remains available.", True)
                return
            self._active += 1
            self.busyChanged.emit()
        pool = self._reads if background else self._urgent if urgent else self._actions
        def work():
            try:
                self._completed.emit(name, function(), "")
            except Exception as exc:
                if name != "reconnect":
                    logging.exception("Native operation failed: %s", name)
                else:
                    logging.debug("Automatic detection retry: %s", exc)
                self._completed.emit(name, None, str(exc))
        pool.submit(work)

    @Slot()
    def refresh_state(self):
        if self._poll_pending or self._closed:
            return
        self._poll_pending = True
        self._submit("state", self._read_state, background=True)

    def _read_state(self):
        # Read, project and serialize on the background reader; the GUI thread
        # only swaps in the finished string.
        state = self.dashboard.state()
        return state, (ui_state_json(state) if isinstance(state, dict) and "channels" in state else None)

    def _accept(self, state, payload=None):
        if isinstance(state, dict) and "channels" in state:
            # The full state stays here for native operations; QML gets its view.
            self._cached = state
            self._state = payload if payload is not None else ui_state_json(state)
            self.stateChanged.emit()

    @Slot(str, object, str)
    def _finish(self, name, result, error):
        if name == "state":
            self._poll_pending = False
            if not error:
                self._accept(*result)
            else:
                self.notice.emit(f"Status refresh failed: {error}", True)
            return
        if name == "ports":
            if not error:
                self._ports = json.dumps(result)
                self.portsChanged.emit()
            else:
                self.notice.emit(f"Port list unavailable: {error}", True)
            return
        if name == "dismiss_transition_hint":
            # Presentation only: this background operation never applies targets,
            # clears a Stop lock, or occupies the independent urgent Stop workers.
            if not error:
                self._accept(result)
            self.refresh_state()
            return
        self._active = max(0, self._active - 1)
        self.busyChanged.emit()
        if name == "close":
            if error or not result.get("confirmed", False):
                self._closing = False
                self.busyChanged.emit()
                detail = error or "All four outputs could not be confirmed disabled."
                self.notice.emit("STOP NOT CONFIRMED. The application remains open.", True)
                QMessageBox.critical(None, "Stop not confirmed", f"{detail}\n\nCheck the controller and use the physical emergency stop or isolate actuator power. The application will remain open.")
                self.refresh_state()
                return
            if not result.get("saved", True):
                self._closing = False
                self.busyChanged.emit()
                self.warningNotice.emit("Outputs are off. Recording is not saved; the application remains open. Retry closing after storage recovers.")
                self.refresh_state()
                return
            if not result.get("receipt_saved", True):
                self._closing = False
                self.busyChanged.emit()
                self.warningNotice.emit("Outputs are off and recording is saved. Quit receipt could not be saved; the application remains open.")
                self.refresh_state()
                return
            if result.get("restore_warning"):
                # Still closing (busy): no Start or reconnection until decided.
                self.refresh_state()
                self._ask_exit_despite_restore(str(result["restore_warning"]), self._restore_decision)
                return
            self._closed = True
            self._timer.stop()
            self._reconnect_timer.stop()
            self.closeReady.emit()
            return
        if error:
            if name != "reconnect":
                self.notice.emit(error, True)
        elif name in ("csv", "json"):
            self.notice.emit(f"Saved {result}", False)
        elif name == "targets" and result.get("target_update_rejected"):
            self._accept(result)
            self.warningNotice.emit(str(result["target_update_rejected"]))
        elif name == "targets" and result.get("target_update_noop"):
            self._accept(result)
            self.notice.emit("Targets unchanged.", False)
        else:
            self._accept(result)
            if name in ("stop", "emergency", "startup", "reconnect", "connect_serial") and not result.get("safety", {}).get("stop_confirmed"):
                self.notice.emit("STOP NOT CONFIRMED. Check the controller and use the physical emergency stop or isolate actuator power.", True)
            elif name == "stop":
                message, pending = stop_notice(result)
                (self.warningNotice.emit(message) if pending else self.notice.emit(message, False))
                ready = completed_run(result)
                if ready:
                    self.recordingSaved.emit(ready)
            else:
                engine = CONTROL_ENGINES.get(((result.get("run") or {}) if name == "start" else {}).get("control_engine"))
                messages = {"startup": "Controller connected. All four outputs are confirmed disabled. Enter targets to begin.", "connect_serial": "Controller connected. All four outputs are confirmed disabled.", "start": f"Run started with {engine} feedback. CSV is saved automatically." if engine else "Run started. CSV is saved automatically.", "stop": "All four outputs are confirmed disabled. Run saved.", "emergency": "All four output-disable flags confirmed. Stop lock remains active.", "reset": "Stop lock reset. Outputs remain disabled until Start.", "override": "Lock cleared. Fresh readback confirms all outputs off. Press Start when ready.", "connect": "Connection updated.", "disconnect": "Controller disconnected.", "targets": "Targets applied. Recording continues.", "cooling": "Compressor cooling started. It stops by itself at the target and saves its recording."}
                self.notice.emit("Controller reconnected. All four outputs are off." if name == "reconnect" else messages.get(name, "Done."), False)
        self.refresh_state()

    @Slot()
    def _retry_connection(self):
        # Discovery never restores targets, recording or output enables. Fault
        # stop remains latched after a successful safe-off reconnection.
        if (not self._auto_connect_enabled or not self.allow_hardware or self._closed
                or self._closing or self.busy or self.dashboard.done.is_set()
                or self.dashboard.recording or self.dashboard.mode != "serial"):
            return
        if not self.dashboard.connected or self.dashboard.connection_lost:
            self._submit("reconnect", lambda: self.dashboard.connect_and_stop({
                "port": "AUTO", "baudrate": self.dashboard.baudrate,
                "address": self.dashboard.address}))

    # Every Start names its engine. The older slots remain callable and choose
    # Software explicitly; none of them can reach the backend's legacy default.
    @Slot(float, float)
    def startRun(self, temperature, humidity):
        data = {"setpoints": [temperature, temperature, humidity, humidity], "bindings": {"temperature": True, "humidity": True},
                "control_mode": "single", "control_engine": DEFAULT_CONTROL_ENGINE}
        self._submit("start", lambda: self.dashboard.start(data))

    @Slot(str, str)
    def startOptionalRun(self, temperature, humidity):
        self.startControlRun(temperature, humidity, "single", DEFAULT_CONTROL_ENGINE)

    @Slot(str, str, str)
    def startConfiguredRun(self, temperature, humidity, mode):
        self.startControlRun(temperature, humidity, mode, DEFAULT_CONTROL_ENGINE)

    # The interface's only Start path: targets, Single/Hold and Classic/Software.
    @Slot(str, str, str, str)
    def startControlRun(self, temperature, humidity, mode, engine):
        self._submit("start", lambda: self.dashboard.start(start_request(temperature, humidity, mode, engine)))

    # Advanced: one-shot standalone compressor cooling (idle only, never part of
    # an experiment). The backend re-validates and owns the restart protection.
    @Slot(str)
    def startCooling(self, temperature):
        self._submit("cooling", lambda: self.dashboard.start_cooling(cooling_request(temperature)))

    @Slot(str, str)
    def updateTargets(self, temperature, humidity):
        self._submit("targets", lambda: self.dashboard.update_targets(target_draft(temperature, humidity)))

    @Slot(str, str, str)
    def updateFeedbackTiming(self, heating, humidifying, drying):
        values = dict(heating_steady_off_s=heating, humidifying_off_s=humidifying,
                      drying_off_s=drying)
        self._submit("feedback_timing", lambda: self.dashboard.update_feedback_timing(values))

    @Slot(str)
    def dismissTargetTransitionHint(self, transition_id):
        if not isinstance(transition_id, str) or not transition_id:
            return
        def dismiss():
            self.dashboard.dismiss_target_transition_hint(transition_id)
            return self.dashboard.state()
        self._submit("dismiss_transition_hint", dismiss, background=True)

    @Slot()
    def stopRun(self):
        self.dashboard.latch_stop(False)
        self._submit("stop", lambda: self.dashboard.stop(False), urgent=True)

    @Slot()
    def emergencyStop(self):
        # Latch immediately on the GUI thread, before a worker waits for I/O.
        self.dashboard.latch_stop(True)
        self._submit("emergency", self.dashboard.stop, urgent=True)

    @Slot()
    def resetEmergency(self):
        self._submit("reset", self.dashboard.reset_emergency)

    @Slot()
    def overrideStopLock(self):
        # The controller readback runs off the GUI thread. Stop All keeps its
        # independent urgent worker and can supersede this verification.
        self._submit("override", self.dashboard.override_stop_lock)

    @Slot(str, str, int, int)
    def connectDevice(self, mode, port, baudrate, address):
        if mode == "serial" and not self.allow_hardware:
            self.notice.emit("Hardware connections are disabled in preview and smoke-test modes.", True)
            return
        data = {"mode": mode, "port": port, "baudrate": baudrate, "address": address}
        self._auto_connect_enabled = mode == "serial" and port.upper() == "AUTO"
        if mode == "serial":
            self._submit("connect_serial", lambda: self.dashboard.connect_and_stop(data))
        else:
            self._submit("connect", lambda: self.dashboard.connect(data))

    @Slot()
    def disconnectDevice(self):
        self._auto_connect_enabled = False
        self._submit("disconnect", self.dashboard.disconnect)

    @Slot()
    def refreshPorts(self):
        if not self.allow_hardware:
            return
        def read_ports():
            from serial.tools import list_ports
            return [{"device": p.device, "description": p.description} for p in list_ports.comports()]
        self._submit("ports", read_ports, background=True)

    def _export_run(self, run_id):
        if run_id:
            return run_id
        if self._cached.get("run"):
            return self._cached["run"]["id"]
        if self._cached.get("runs"):
            return self._cached["runs"][0]["id"]
        self.notice.emit("Start a run before exporting data.", True)
        return None

    @Slot(str)
    def exportCsv(self, run_id):
        run_id = self._export_run(run_id)
        if not run_id:
            return
        self._choose_export(run_id, "csv")

    @Slot(str)
    def exportJson(self, run_id):
        run_id = self._export_run(run_id)
        if not run_id:
            return
        self._choose_export(run_id, "json")

    def _choose_export(self, run_id, kind):
        # Non-modal Qt file chooser keeps Stop All accessible in the main window.
        dialog = QFileDialog(None, f"Export {kind.upper()}")
        dialog.setOption(QFileDialog.Option.DontUseNativeDialog, True)
        dialog.setOption(QFileDialog.Option.DontConfirmOverwrite, True)
        dialog.setWindowModality(Qt.WindowModality.NonModal)
        dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
        dialog.setFileMode(QFileDialog.FileMode.AnyFile)
        dialog.setNameFilter(f"{kind.upper()} files (*.{kind})")
        dialog.setDefaultSuffix(kind)
        dialog.setDirectory(str(Path.home() / "Documents"))
        runs = [self._cached.get("run") or {}, *self._cached.get("runs", [])]
        metadata = next((run for run in runs if run.get("id") == run_id), {})
        filename = eastern_export_name(run_id, kind, metadata.get("started_at"))
        if metadata.get("mode") == "simulation":
            filename = "Simulation - " + filename
        dialog.selectFile(filename)
        self._export_dialogs.append(dialog)
        def accepted():
            selected = dialog.selectedFiles()
            if selected:
                destination = Path(selected[0])
                if destination.exists():
                    self._confirm_overwrite(run_id, kind, destination)
                else:
                    self._submit(kind, lambda: self._write_export(run_id, kind, destination))
        def finished(_result):
            if dialog in self._export_dialogs:
                self._export_dialogs.remove(dialog)
            dialog.deleteLater()
        dialog.accepted.connect(accepted)
        dialog.finished.connect(finished)
        dialog.show()

    def _confirm_overwrite(self, run_id, kind, destination):
        dialog = QMessageBox(QMessageBox.Icon.Question, "Replace exported file?", f"Replace this file?\n{destination}")
        dialog.setWindowModality(Qt.WindowModality.NonModal)
        replace = dialog.addButton("Replace", QMessageBox.ButtonRole.AcceptRole)
        cancel = dialog.addButton(QMessageBox.StandardButton.Cancel)
        dialog.setDefaultButton(cancel)
        self._export_dialogs.append(dialog)
        def finished(_result):
            if dialog.clickedButton() == replace:
                self._submit(kind, lambda: self._write_export(run_id, kind, destination))
            self._export_dialogs.remove(dialog)
            dialog.deleteLater()
        dialog.finished.connect(finished)
        dialog.show()

    def _write_export(self, run_id, kind, destination):
        resolved = destination.resolve()
        source_root = self.dashboard.data_dir.resolve()
        backup_root = getattr(self.dashboard, "recovery_dir", None)
        recording_roots = [source_root] + ([Path(backup_root).resolve()] if backup_root else [])
        if resolved.name.lower() in ("samples.csv", "run.json") and any(root in resolved.parents for root in recording_roots):
            raise ValueError("Choose a different filename. The original recording must be preserved.")
        if kind == "csv":
            with self.dashboard.log_lock:
                self.dashboard.ensure_run_saved(run_id)
                text = (self.dashboard.run_path(run_id) / "samples.csv").read_text(encoding="utf-8-sig")
            content = operator_csv(text)
        else:
            with self.dashboard.log_lock:
                content = json.dumps(self.dashboard.export_json(run_id), ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")
        atomic_export(destination, content)
        return str(destination)

    @Slot()
    def openDataFolder(self):
        location = self._cached.get("storage_location") or self.dashboard.data_dir
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(location)))

    @Slot()
    def requestClose(self):
        if self._closing or self._closed or self._close_prompt_open:
            return
        if self.allow_hardware:
            # Asking must not latch a stop or change any output. Cancel leaves
            # the current control and recording session completely intact.
            self._close_prompt_open = True
            try:
                confirmed = self._confirm_exit()
            finally:
                self._close_prompt_open = False
            if not confirmed:
                return
        self._closing = True
        self.busyChanged.emit()
        self.dashboard.latch_stop(False)
        self._submit("close", self._close_sequence, urgent=True)

    @Slot(object)
    def _request_command_quit(self, command):
        # The command worker only emits a queued Qt signal. This owner-thread
        # admission repeats all optimistic guards before user intent is latched.
        try:
            self.dashboard.target_commands.guard_quit(self.dashboard, command)
            if self._closing or self._closed or self._close_prompt_open:
                raise ValueError("Native close is already pending")
        except (ValueError, KeyError) as exc:
            self.dashboard.target_commands._ack(self.dashboard, command["command_id"], "rejected", message=str(exc))
            return
        self._command_quit = dict(command)
        self._closing = True
        self.busyChanged.emit()
        self.dashboard.latch_stop(False)
        self._submit("close", self._close_sequence, urgent=True)

    def _finish_command_close(self, result):
        command = self._command_quit
        if command is None:
            return result
        success = bool(result.get("confirmed") and result.get("saved") and not result.get("restore_warning"))
        try:
            self.dashboard.target_commands._ack(self.dashboard, command["command_id"],
                "applied" if success else "rejected", require_receipt=True,
                message=("Normal close guards passed; native exit requested" if success
                         else "Normal quit blocked; the application remains open"),
                outcome=dict(off_confirmed=bool(result.get("confirmed")),
                    recording_saved=bool(result.get("saved")),
                    restoration_warning=result.get("restore_warning"), native_exit_requested=success))
        except OSError:
            result = dict(result, receipt_saved=False)
        finally:
            # A later explicit GUI close cannot acknowledge this old command.
            self._command_quit = None
        return result

    def _close_sequence(self, accept_restore_warning=False):
        dashboard = self.dashboard
        # Even an idle connected controller must receive fresh four-channel
        # disable commands and confirmed readback before normal window exit.
        if dashboard.connected or dashboard.recording or dashboard.control_owned:
            dashboard.stop(False)
            if not dashboard.stop_confirmed:
                return self._finish_command_close({"confirmed": False})
        # A Start may have been preparing when the window was closed.
        # Wait off the GUI thread for that operation to observe the latch,
        # then check its final hardware ownership before closing the port.
        with dashboard.operations:
            still_owned = dashboard.recording or dashboard.control_owned or (dashboard.connected and not dashboard.stop_confirmed)
        if still_owned:
            dashboard.stop(False)
            if not dashboard.stop_confirmed:
                return self._finish_command_close({"confirmed": False})
        with dashboard.operations:
            # A storage warning may mean samples exist only in memory.
            # Keep the stopped application alive until they can be saved.
            run = dashboard.run
            if run is not None:
                try:
                    dashboard.ensure_run_saved(run["id"])
                except OSError as exc:
                    logging.warning("Window exit deferred until recording is saved: %s", exc)
                    return self._finish_command_close({"confirmed": True, "saved": False})
            # Outputs are off and the recording (with its restoration result) is
            # saved. Unrestored settings are the operator's decision: the port
            # stays open until then and nothing claims the restoration succeeded.
            warning = getattr(dashboard, "profile_restore_warning", None)
            if warning and not accept_restore_warning:
                return self._finish_command_close({"confirmed": True, "saved": True, "restore_warning": str(warning)})
            result = self._finish_command_close({"confirmed": True, "saved": True})
            if not result.get("receipt_saved", True):
                return result
            dashboard.close()
        return result

    def _restore_decision(self, exit_anyway):
        if self._closed:
            return
        if not exit_anyway:
            self._closing = False
            self.busyChanged.emit()
            self.notice.emit("Outputs are off and the recording is saved. The application stays open.", False)
            self.refresh_state()
            return
        # Exit Anyway repeats the same sequence: fresh all-off confirmation and
        # save first. It only ever disables outputs; a failed save still keeps
        # the application open.
        self.dashboard.latch_stop(False)
        self._submit("close", lambda: self._close_sequence(accept_restore_warning=True), urgent=True)

    @staticmethod
    def _restore_warning_dialog(detail):
        dialog = QMessageBox(QMessageBox.Icon.Warning, "Settings not fully restored",
                             "All four outputs are off and the recording is saved, but the controller's "
                             "original settings were not fully restored.")
        dialog.setInformativeText(detail)
        dialog.setWindowModality(Qt.WindowModality.NonModal)
        stay = dialog.addButton("Stay Open", QMessageBox.ButtonRole.RejectRole)
        exit_anyway = dialog.addButton("Exit Anyway", QMessageBox.ButtonRole.DestructiveRole)
        dialog.setDefaultButton(stay)
        dialog.setEscapeButton(stay)
        return dialog, stay, exit_anyway

    def _ask_exit_despite_restore(self, detail, decide):
        # Non-modal so Stop All stays reachable; closing the box means Stay Open.
        dialog, _stay, exit_anyway = self._restore_warning_dialog(detail)
        self._decision_dialogs.append(dialog)
        def finished(_result):
            chosen = dialog.clickedButton() is exit_anyway
            if dialog in self._decision_dialogs:
                self._decision_dialogs.remove(dialog)
            dialog.deleteLater()
            decide(chosen)
        dialog.finished.connect(finished)
        dialog.show()

    def _confirm_exit(self):
        dialog = QMessageBox(QMessageBox.Icon.Question, "Stop & Exit?",
                             "All four outputs will be turned off and the recording saved.",
                             QMessageBox.StandardButton.Cancel)
        stop_exit = dialog.addButton("Stop & Exit", QMessageBox.ButtonRole.AcceptRole)
        cancel = dialog.button(QMessageBox.StandardButton.Cancel)
        dialog.setDefaultButton(cancel)
        dialog.setEscapeButton(cancel)
        dialog.exec()
        return dialog.clickedButton() is stop_exit

    def dispose(self):
        self._closed = True
        self._timer.stop()
        self._reconnect_timer.stop()
        for executor in (self._reads, self._actions, self._urgent):
            executor.shutdown(wait=True, cancel_futures=True)
        self._sampling.join(timeout=3)


class SingleInstance(QObject):
    activate = Signal()

    def __init__(self, directory: Path, parent=None):
        super().__init__(parent)
        # A different data directory or a copied build must not create a second
        # native controller process for the same Windows user.
        user_key = hashlib.sha256(str(Path.home()).lower().encode()).hexdigest()[:20]
        self.name = "KCMControlNative-" + user_key
        self.lock = QLockFile(str(Path(tempfile.gettempdir()) / (self.name + ".lock")))
        self.lock.setStaleLockTime(0)
        self.server = QLocalServer(self)

    def acquire(self):
        if not self.lock.tryLock(0):
            socket = QLocalSocket(self)
            socket.connectToServer(self.name)
            if socket.waitForConnected(1000):
                socket.write(b"activate")
                socket.waitForBytesWritten(1000)
                socket.disconnectFromServer()
            return False
        QLocalServer.removeServer(self.name)
        if not self.server.listen(self.name):
            self.lock.unlock()
            raise RuntimeError("Unable to create the application's single-instance channel.")
        self.server.newConnection.connect(self._activate)
        return True

    @Slot()
    def _activate(self):
        while self.server.hasPendingConnections():
            socket = self.server.nextPendingConnection()
            socket.disconnectFromServer()
            socket.deleteLater()
        self.activate.emit()

    def release(self):
        self.server.close()
        self.lock.unlock()


class WindowCloseGuard(QObject):
    """Keep the native close policy effective even if a QML handler changes."""
    def __init__(self, backend, parent=None):
        super().__init__(parent)
        self.backend = backend

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Close and not self.backend._closed:
            event.ignore()
            QTimer.singleShot(0, self.backend.requestClose)
            return True
        return super().eventFilter(watched, event)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--handover-run", help=argparse.SUPPRESS)
    parser.add_argument("--example", action="store_true", help="Preview the installed example without connecting a controller")
    parser.add_argument("--preview", action="store_true", help="Use simulation only; all hardware connections are disabled")
    parser.add_argument("--smoke-test", action="store_true", help="Load native QML, capture a screenshot, and exit without connecting hardware")
    parser.add_argument("--smoke-delay-ms", type=int, default=2500)
    args = parser.parse_args(argv)
    preview = args.preview or args.example or args.smoke_test or sys.platform == "darwin"
    data_dir, logs = storage_paths(args.data_dir, preview=preview)
    logs.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=logs / "native.log", level=logging.INFO, encoding="utf-8", format="%(asctime)s %(levelname)s %(message)s")
    for handler in logging.getLogger().handlers:
        handler.setFormatter(EasternLogFormatter("%(asctime)s %(levelname)s %(message)s"))
    if sys.stdout is None:
        sys.stdout = (logs / "native-output.log").open("a", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = sys.stdout
    QQuickStyle.setStyle("Basic")
    qt = QApplication([sys.argv[0]])
    for path in sorted((APP_ROOT / "assets" / "fonts").glob("*.ttf")):
        if QFontDatabase.addApplicationFont(str(path)) < 0:
            raise RuntimeError(f"Unable to load the application font {path.name}")
    qt.setApplicationName("Evapo Rate")
    qt.setApplicationDisplayName("Evapo Rate · Live Settings")
    qt.setOrganizationName("KCM Control")
    qt.setWindowIcon(QIcon(str(APP_ROOT / "assets" / "kcm.ico")))
    qt.setQuitOnLastWindowClosed(False)
    data_dir.mkdir(parents=True, exist_ok=True)
    instance = SingleInstance(data_dir, qt)
    if not instance.acquire():
        return 0
    recovery_dir = None
    if args.data_dir is None and not preview:
        local_data = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
        recovery_dir = local_data / "KCM-Control" / "Recovery"
    dashboard = Dashboard(data_dir, recovery_dir=recovery_dir,
                          handover_run=args.handover_run if not preview else None)
    bridge = Backend(dashboard, allow_hardware=not preview, auto_connect=not preview)
    archive_plots = ArchivePlots(dashboard, atomic_export, bridge)
    bridge.recordingSaved.connect(archive_plots.saveCompletedRun)
    archive_plots.reportReady.connect(bridge.notice.emit)
    engine = QQmlApplicationEngine()
    engine.rootContext().setContextProperty("backend", bridge)
    engine.rootContext().setContextProperty("archivePlots", archive_plots)
    engine.load(QUrl.fromLocalFile(str(APP_ROOT / "qml" / "Main.qml")))
    if not engine.rootObjects():
        dashboard.close()
        bridge.dispose()
        instance.release()
        raise RuntimeError("The native interface could not be loaded. See data/logs/native-output.log.")
    window = engine.rootObjects()[0]
    close_guard = WindowCloseGuard(bridge, window)
    window.installEventFilter(close_guard)
    def activate():
        window.showNormal()
        window.raise_()
        window.requestActivate()
    instance.activate.connect(activate)
    archive_plots.return_to_main = activate
    def safe_quit():
        window.setProperty("closeAllowed", True)
        qt.quit()
    bridge.closeReady.connect(safe_quit)
    logging.info("Native Qt Quick ready; pid=%s; startup=%s; data=%s", os.getpid(), "preview" if preview else "serial safe-off", data_dir)
    if args.example:
        root = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else APP_ROOT.parent
        QTimer.singleShot(400, lambda: archive_plots.openPath(root / "Example" / "Chamber test - drying steps.csv"))
    if args.smoke_test:
        def smoke():
            report = {"pid": os.getpid(), "mode": dashboard.mode, "recording": dashboard.recording, "channels": len(dashboard.channels), "native_qml": True, "simulation_controller": type(dashboard.controller).__name__, "hardware_opened": dashboard.mode == "serial", "hardware_allowed": bridge.allow_hardware, "data_directory": str(data_dir), "window_width": window.width(), "window_height": window.height(), "ui_font": window.property("font").family()}
            if args.example:
                report["example_loaded"] = bool(archive_plots.view.png)
                if archive_plots.view.png:
                    atomic_export(logs / "example.png", archive_plots.view.png)
                    archive_plots.view.grab().save(str(logs / "plot-window.png"))
            report["display_time_zone"] = "America/New_York"
            report["eastern_time_zone_valid"] = EASTERN_TIME_ZONE.isValid()
            report["eastern_summer_check"] = eastern_date_time("2026-07-15T12:00:00+00:00")
            report["eastern_winter_check"] = eastern_date_time("2026-01-15T12:00:00+00:00")
            screenshot = logs / "native-smoke.png"
            report["screenshot_saved"] = window.grabWindow().save(str(screenshot))
            (logs / "native-smoke.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
            bridge.requestClose()
        QTimer.singleShot(max(500, min(30000, args.smoke_delay_ms)), smoke)
    try:
        return qt.exec()
    finally:
        archive_plots.dispose()
        dashboard.close()
        bridge.dispose()
        instance.release()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        logging.exception("Native application failure")
        if QApplication.instance():
            QMessageBox.critical(None, "Evapo Rate", str(exc))
        raise SystemExit(1)
