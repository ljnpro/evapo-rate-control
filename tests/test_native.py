"""Native bridge tests: no serial port, web server or browser is created."""
import csv
from datetime import datetime
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
sys.path.insert(0, str(ROOT / "app" / "qt_vendor"))
from PySide6.QtCore import QTimer, Qt, QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication, QMessageBox
from native import Backend, eastern_clock, eastern_date_time, eastern_export_name, target_draft
from server import Dashboard
from operator_export import HEADERS as OPERATOR_HEADERS

QT_APP = QApplication.instance() or QApplication([])
QT_APP.setQuitOnLastWindowClosed(False)


def wait_until(predicate, seconds=3):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        QT_APP.processEvents()
        if predicate():
            return
        time.sleep(.01)
    raise AssertionError("Native asynchronous operation did not complete")


class EasternTimeTests(unittest.TestCase):
    def test_summer_and_winter_do_not_use_host_zone(self):
        self.assertEqual(eastern_date_time("2026-07-15T12:00:00+00:00"), "2026-07-15 08:00 EDT")
        self.assertEqual(eastern_date_time("2026-01-15T12:00:00+00:00"), "2026-01-15 07:00 EST")

    def test_fall_back_hour_is_unambiguous_and_spring_gap_is_skipped(self):
        for iso, expected in (
            ("2026-11-01T05:30:00+00:00", "01:30:00 EDT"),
            ("2026-11-01T06:30:00+00:00", "01:30:00 EST"),
            ("2026-03-08T06:59:59+00:00", "01:59:59 EST"),
            ("2026-03-08T07:00:00+00:00", "03:00:00 EDT"),
        ):
            self.assertEqual(eastern_clock(datetime.fromisoformat(iso).timestamp() * 1000), expected)

    def test_export_name_uses_eastern_start_time_and_unique_suffix(self):
        self.assertEqual(eastern_export_name("20261030-031042-69180a", "csv", "2026-10-29T19:10:43.075+00:00"),
                         "Evapo-Rate_20261029-151043-EDT-69180a.csv")
        self.assertEqual(eastern_export_name("opaque-id", "json", None), "opaque-id.json")
        self.assertEqual(eastern_clock(float("nan")), "—")
        self.assertEqual(eastern_date_time("not a timestamp"), "—")


class NativeBridgeTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.app = Dashboard(Path(self.directory.name) / "runs")
        self.bridge = Backend(self.app)
        self.real_confirm_exit = Backend._confirm_exit
        close_confirmation = patch.object(Backend, "_confirm_exit", return_value=True)
        self.close_confirmation = close_confirmation.start()
        self.addCleanup(close_confirmation.stop)
        self.notices = []
        self.bridge.notice.connect(lambda message, error: self.notices.append((message, error)))
        wait_until(lambda: json.loads(self.bridge.stateJson).get("mode") == "simulation")

    def tearDown(self):
        for dialog in list(self.bridge._export_dialogs):
            dialog.reject()
        self.app.close()
        self.bridge.dispose()
        QT_APP.processEvents()
        # Deliver deferred dialog destruction before the next test installs another bridge.
        self.bridge.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QT_APP.processEvents()
        self.directory.cleanup()

    def test_native_start_stop_and_export_preserves_original_recording(self):
        # This fixture starts with verified long-OFF history, rather than a
        # fresh unknown device whose ordinary OFF floors are still pending.
        self.app.supervisor.invalidate_output_off_proof()
        self.app.supervisor.restore_output_off_ages({2: 3600., 3: 3600., 4: 3600.})
        self.bridge.startRun(25., 50.)
        wait_until(lambda: not self.bridge.busy and self.app.recording)
        self.assertTrue(self.app.control_owned)
        self.assertEqual(self.app.run["enabled_pairs"], dict(temperature=True, humidity=True))
        self.assertEqual(self.app.state()["interlock"]["temperature"]["remaining_s"], 0)
        self.assertEqual(self.app.state()["interlock"]["humidity"]["remaining_s"], 0)
        # This bridge/export scenario assumes paired temperature observations
        # already exist. Unconfirmed mist intentionally waits without that
        # history; testing cold-start readiness belongs to the control suite.
        stamp = time.monotonic()
        temperature = sum(channel["pv"] for channel in self.app.channels[:2]) / 2
        humidity_model = self.app.supervisor.pairs[1].control.response_model
        humidity_model.environment_samples = [(stamp - 60. + i, temperature) for i in range(61)]
        self.assertTrue(humidity_model.compensation_ready(stamp))
        self.app.poll_once()
        self.assertEqual(self.app.controller.disabled, [True, False, True, False])
        self.bridge.stopRun()
        wait_until(lambda: not self.bridge.busy and self.app.stop_confirmed)
        run_id = self.app.run["id"]
        source = self.app.run_path(run_id) / "samples.csv"
        original = source.read_bytes()
        destination = Path(self.directory.name) / "export.csv"
        self.bridge._write_export(run_id, "csv", destination)
        self.assertEqual(source.read_bytes(), original)
        self.assertTrue(destination.read_bytes().startswith(b"\xef\xbb\xbf"))
        rows = list(csv.DictReader(io.StringIO(destination.read_text(encoding="utf-8-sig"))))
        self.assertEqual(tuple(rows[0]), OPERATOR_HEADERS)
        raw_rows = list(csv.DictReader(io.StringIO(original.decode("utf-8-sig"))))
        self.assertEqual(len(rows), len(raw_rows))
        self.assertEqual(raw_rows[0]["control_mode"], "single")
        self.assertEqual(raw_rows[0]["target_revision"], "0")
        for compact, raw in zip(rows, raw_rows):
            self.assertEqual(compact["Elapsed_s"], raw["elapsed_s"])
            for field, pair in (("Temperature_Mean_C", "temperature"), ("Humidity_Mean_pctRH", "humidity")):
                self.assertAlmostEqual(float(compact[field]), float(raw[pair + "_mean"]), places=2)
                self.assertEqual(raw[pair + "_enabled"], "True")
                self.assertEqual(raw[pair + "_difference_warning"], "False")
            for channel, name in enumerate(OPERATOR_HEADERS[4:], 1):
                self.assertEqual(compact[name], "On" if raw[f"reported_on{channel}"] == "True" else "Off")
        with self.assertRaisesRegex(ValueError, "original recording"):
            self.bridge._write_export(run_id, "csv", source)
        with self.assertRaisesRegex(ValueError, "original recording"):
            self.bridge._write_export(run_id, "json", self.app.run_path(run_id) / "run.json")

    def test_optional_temperature_does_not_convert_blank_humidity_to_zero(self):
        device = self.app.controller
        humidity_sp = list(device.sp[2:])
        with patch.object(device, "set_setpoint", wraps=device.set_setpoint) as write_sp:
            self.bridge.startOptionalRun("25", "  \t ")
            wait_until(lambda: not self.bridge.busy and self.app.recording)
            self.assertEqual([call.args for call in write_sp.call_args_list], [(1, 24.), (2, 26.)])
            self.assertEqual(self.app.run["control_engine"], "software")
            self.assertEqual(self.app.run["setpoints"], [25., 25., None, None])
        self.assertEqual(device.sp[2:], humidity_sp)
        self.assertEqual(self.app.run["setpoints"], [25., 25., None, None])
        self.assertEqual(self.app.run["enabled_pairs"], dict(temperature=True, humidity=False))
        self.assertEqual(self.app.state()["interlock"]["humidity"]["phase"], "disabled")
        self.bridge.stopRun()
        wait_until(lambda: not self.bridge.busy and self.app.stop_confirmed)
        run_id = self.app.run["id"]
        destination = Path(self.directory.name) / "temperature-only.csv"
        self.bridge._write_export(run_id, "csv", destination)
        rows = list(csv.DictReader(io.StringIO(destination.read_text(encoding="utf-8-sig"))))
        self.assertTrue(rows)
        self.assertTrue(all(row["Drying"] == row["Humidifying"] == "Off" for row in rows))
        self.assertTrue(rows[0]["Humidity_Mean_pctRH"])
        with (self.app.run_path(run_id) / "samples.csv").open(encoding="utf-8-sig", newline="") as stream:
            raw_rows = list(csv.DictReader(stream))
        self.assertTrue(all(row["temperature_enabled"] == "True" and row["humidity_enabled"] == "False" for row in raw_rows))
        self.assertEqual(raw_rows[0]["humidity_phase"], "disabled")

    def test_optional_humidity_does_not_convert_blank_temperature_to_zero(self):
        device = self.app.controller
        temperature_sp = list(device.sp[:2])
        with patch.object(device, "set_setpoint", wraps=device.set_setpoint) as write_sp:
            self.bridge.startOptionalRun("\t ", " 55 ")
            wait_until(lambda: not self.bridge.busy and self.app.recording)
            self.assertEqual([call.args for call in write_sp.call_args_list], [(3, 50.), (4, 60.)])
            self.assertEqual(self.app.run["control_engine"], "software")
            self.assertEqual(self.app.run["setpoints"], [None, None, 55., 55.])
        self.assertEqual(device.sp[:2], temperature_sp)
        self.assertEqual(self.app.run["setpoints"], [None, None, 55., 55.])
        self.assertEqual(self.app.run["enabled_pairs"], dict(temperature=False, humidity=True))

    def test_optional_blank_or_invalid_targets_never_write(self):
        device = self.app.controller
        with patch.object(device, "set_setpoint", wraps=device.set_setpoint) as write_sp, patch.object(device, "set_output_disabled", wraps=device.set_output_disabled) as write_output:
            for temperature, humidity in (("", " "), ("abc", "50"), ("nan", ""), ("", "inf")):
                with self.subTest(temperature=temperature, humidity=humidity):
                    notices_before = len(self.notices)
                    self.bridge.startOptionalRun(temperature, humidity)
                    wait_until(lambda: not self.bridge.busy and len(self.notices) > notices_before)
                    self.assertTrue(self.notices[-1][1])
                    self.assertFalse(self.app.recording)
            write_sp.assert_not_called()
            write_output.assert_not_called()

    def test_configured_hold_and_live_optional_targets_export_revisions(self):
        self.app.done.set()
        self.bridge._sampling.join(timeout=2)
        self.bridge.startConfiguredRun("25,0", "", "hold")
        wait_until(lambda: not self.bridge.busy and self.app.recording)
        self.assertEqual(self.app.run["control_mode"], "hold")
        self.bridge.updateTargets("", "55")
        wait_until(lambda: not self.bridge.busy and self.app.run["target_revision"] == 1)
        self.assertEqual(self.app.run["setpoints"], [None, None, 55., 55.])
        self.assertEqual(self.app.run["control_mode"], "hold")
        self.bridge.updateTargets("", "")
        wait_until(lambda: not self.bridge.busy and self.app.run["target_revision"] == 2)
        self.assertTrue(self.app.recording)
        self.assertTrue(all(self.app.controller.disabled))
        self.bridge.stopRun()
        wait_until(lambda: not self.bridge.busy and self.app.stop_confirmed)
        run_id = self.app.run["id"]
        csv_path, json_path = (Path(self.directory.name) / name for name in ("revisions.csv", "revisions.json"))
        self.bridge._write_export(run_id, "csv", csv_path)
        self.bridge._write_export(run_id, "json", json_path)
        with csv_path.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(tuple(rows[-1]), OPERATOR_HEADERS)
        with (self.app.run_path(run_id) / "samples.csv").open(encoding="utf-8-sig", newline="") as stream:
            raw_rows = list(csv.DictReader(stream))
        self.assertEqual(len(raw_rows), len(rows))
        self.assertEqual({row["control_mode"] for row in raw_rows}, {"hold"})
        self.assertEqual({int(row["target_revision"]) for row in raw_rows}, {0, 1, 2})
        self.assertEqual(raw_rows[-1]["temperature_target"], "")
        self.assertEqual(raw_rows[-1]["humidity_target"], "")
        exported = json.loads(json_path.read_text(encoding="utf-8"))
        self.assertEqual(len(exported["metadata"]["target_history"]), 3)
        self.assertEqual(exported["samples"][-1]["target_revision"], 2)
        self.assertIs(exported["samples"][-1]["temperature_reached"], False)

    def test_invalid_mode_and_live_draft_report_error_without_writes(self):
        self.app.done.set()
        self.bridge._sampling.join(timeout=2)
        device = self.app.controller
        with patch.object(device, "set_setpoint", wraps=device.set_setpoint) as sp, patch.object(device, "set_output_disabled", wraps=device.set_output_disabled) as output:
            self.bridge.startConfiguredRun("25", "50", "unknown")
            wait_until(lambda: not self.bridge.busy)
            self.assertTrue(self.notices[-1][1])
            sp.assert_not_called()
            output.assert_not_called()
        self.bridge.startConfiguredRun("25", "", "single")
        wait_until(lambda: not self.bridge.busy and self.app.recording)
        with patch.object(device, "set_setpoint", wraps=device.set_setpoint) as sp, patch.object(device, "set_output_disabled", wraps=device.set_output_disabled) as output:
            for draft in (("nan", ""), ("25", "101"), ("25.01", "")):
                self.bridge.updateTargets(*draft)
                wait_until(lambda: not self.bridge.busy)
                self.assertTrue(self.notices[-1][1])
            sp.assert_not_called()
            output.assert_not_called()
        self.assertTrue(self.app.recording)
        self.assertEqual(self.app.run["target_revision"], 0)
        self.assertEqual(target_draft("0", " ")["setpoints"], [0., 0., None, None])

    def test_idle_close_disables_and_verifies_all_outputs_before_exit(self):
        device = self.app.controller
        with patch.object(device, "set_output_disabled", wraps=device.set_output_disabled) as write_output:
            self.bridge.requestClose()
            wait_until(lambda: self.bridge._closed)
        self.assertEqual([call.args for call in write_output.call_args_list], [(1, True), (2, True), (3, True), (4, True)])
        self.assertTrue(self.app.stop_confirmed)

    def test_close_cancel_is_default_and_does_not_latch_or_change_outputs(self):
        self.app.done.set()
        self.bridge._sampling.join(timeout=2)
        self.bridge.startOptionalRun("25", "")
        wait_until(lambda: not self.bridge.busy and self.app.recording)
        self.app.poll_once()
        device = self.app.controller
        previous_outputs = list(device.disabled)
        previous_intent = self.app.stop_intent_revision
        dialogs = []
        def cancel_question():
            for widget in QApplication.topLevelWidgets():
                if isinstance(widget, QMessageBox) and widget.isVisible() and widget.text() == "All four outputs will be turned off and the recording saved.":
                    dialogs.append(widget)
                    self.assertEqual(widget.defaultButton(), widget.button(QMessageBox.StandardButton.Cancel))
                    self.assertTrue(any(button.text() == "Stop & Exit" for button in widget.buttons()))
                    widget.button(QMessageBox.StandardButton.Cancel).click()
        QTimer.singleShot(50, cancel_question)
        with patch.object(self.bridge, "_confirm_exit", side_effect=lambda: self.real_confirm_exit(self.bridge)), \
                patch.object(device, "set_output_disabled", wraps=device.set_output_disabled) as outputs:
            self.bridge.requestClose()
        self.assertEqual(len(dialogs), 1)
        outputs.assert_not_called()
        self.assertFalse(self.bridge._closing)
        self.assertFalse(self.bridge._closed)
        self.assertFalse(self.app.emergency.is_set())
        self.assertEqual(self.app.stop_intent_revision, previous_intent)
        self.assertEqual(device.disabled, previous_outputs)
        self.assertTrue(self.app.recording)
        self.assertTrue(self.app.control_owned)

    def test_preview_close_skips_physical_device_confirmation(self):
        self.bridge.allow_hardware = False
        self.bridge.requestClose()
        wait_until(lambda: self.bridge._closed)
        self.close_confirmation.assert_not_called()
        self.assertFalse(self.app.connected)

    def test_active_optional_run_confirmed_close_stops_and_saves(self):
        self.bridge.startOptionalRun("25", " ")
        wait_until(lambda: not self.bridge.busy and self.app.recording)
        run_id = self.app.run["id"]
        device = self.app.controller
        self.assertTrue(self.app.control_owned)
        with patch.object(device, "set_output_disabled", wraps=device.set_output_disabled) as write_output:
            self.bridge.requestClose()
            self.assertTrue(self.app.emergency.is_set(), "window close must latch immediately")
            wait_until(lambda: self.bridge._closed)
            self.close_confirmation.assert_called_once()
        self.assertEqual([call.args for call in write_output.call_args_list], [(1, True), (2, True), (3, True), (4, True)])
        self.assertFalse(self.app.connected)
        self.assertFalse(self.app.recording)
        self.assertFalse(self.app.control_owned)
        self.assertTrue(self.app.stop_confirmed)
        saved = json.loads((self.app.run_path(run_id) / "export.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["metadata"]["status"], "stopped")
        self.assertTrue(saved["metadata"]["ended_at"])
        self.assertEqual(saved["metadata"]["enabled_pairs"], dict(temperature=True, humidity=False))
        self.assertTrue(all(saved["samples"][-1][f"disabled{i}"] for i in range(1, 5)))

    def test_idle_close_with_unconfirmed_stop_keeps_window_open(self):
        device = self.app.controller
        device.disabled = [False] * 4
        with patch.object(device, "set_output_disabled", side_effect=RuntimeError("injected stop failure")) as write_output, patch.object(QMessageBox, "critical") as warning:
            self.bridge.requestClose()
            wait_until(lambda: warning.call_count > 0 and not self.bridge._closing)
            self.assertEqual([call.args for call in write_output.call_args_list], [(1, True), (2, True), (3, True), (4, True)])
        self.assertFalse(self.bridge._closed)
        self.assertTrue(self.app.connected)
        self.assertFalse(self.app.stop_confirmed)

    def test_close_keeps_buffered_recording_alive_until_storage_recovers(self):
        self.app.done.set()
        self.bridge._sampling.join(timeout=2)
        self.bridge.startOptionalRun("25", "")
        wait_until(lambda: not self.bridge.busy and self.app.recording)
        device = self.app.controller
        warnings, closed = [], []
        self.bridge.warningNotice.connect(warnings.append)
        self.bridge.closeReady.connect(lambda: closed.append(True))
        with patch.object(self.app, "_append_sample_batch", side_effect=PermissionError("Recording file is locked")), \
                patch.object(QMessageBox, "critical") as critical:
            self.app.poll_once()
            self.assertGreater(self.app.state()["storage_buffered_samples"], 0)
            self.bridge.requestClose()
            wait_until(lambda: not self.bridge._closing and not self.bridge.busy)
            self.assertFalse(self.bridge._closed)
            self.assertEqual(closed, [])
            self.assertIs(self.app.controller, device)
            self.assertTrue(self.app.stop_confirmed)
            self.assertTrue(all(device.disabled))
            self.assertGreater(self.app.state()["storage_buffered_samples"], 0)
            critical.assert_not_called()
            self.assertIn("Outputs are off", warnings[-1])
            self.assertIn("not saved", warnings[-1])
        self.bridge.requestClose()
        wait_until(lambda: self.bridge._closed)
        self.assertEqual(closed, [True])
        self.assertEqual(self.app.state()["storage_buffered_samples"], 0)
        self.assertFalse(self.app.connected)

    def test_disconnected_idle_close_does_not_attempt_serial_stop(self):
        self.app.disconnect()
        with patch.object(self.app, "stop", wraps=self.app.stop) as stop:
            self.bridge.requestClose()
            wait_until(lambda: self.bridge._closed)
        stop.assert_not_called()
        self.assertFalse(self.app.connected)

    def test_emergency_runs_while_normal_worker_is_blocked(self):
        gate = threading.Event()
        try:
            self.bridge._submit("csv", lambda: gate.wait(2))
            self.assertTrue(self.bridge.busy)
            self.bridge.emergencyStop()
            self.assertTrue(self.app.emergency.is_set())
            wait_until(lambda: self.app.stop_confirmed)
            self.assertFalse(gate.is_set())
        finally:
            gate.set()
            wait_until(lambda: not self.bridge.busy)

    def test_export_dialog_is_nonmodal_and_does_not_block_stop(self):
        self.bridge.startRun(25., 50.)
        wait_until(lambda: not self.bridge.busy and self.app.recording)
        self.bridge.exportCsv(self.app.run["id"])
        self.assertEqual(len(self.bridge._export_dialogs), 1)
        self.assertEqual(self.bridge._export_dialogs[0].windowModality(), Qt.WindowModality.NonModal)
        self.bridge.emergencyStop()
        wait_until(lambda: self.app.stop_confirmed)
        self.assertTrue(self.bridge._export_dialogs[0].isVisible())
        self.bridge._export_dialogs[0].reject()

    def test_unconfirmed_stop_is_reported_as_error(self):
        result = self.app.state()
        result["safety"]["stop_confirmed"] = False
        self.bridge._finish("stop", result, "")
        self.assertTrue(self.notices[-1][1])
        self.assertIn("STOP NOT CONFIRMED", self.notices[-1][0])

    def test_unchanged_targets_notice_does_not_claim_new_revision(self):
        state = self.app.state()
        state["target_update_noop"] = True
        self.bridge._finish("targets", state, "")
        self.assertEqual(self.notices[-1], ("Targets unchanged.", False))

    def test_rejected_target_edit_warns_without_claiming_applied_or_stopping(self):
        self.app.done.set()
        self.bridge._sampling.join(timeout=2)
        self.bridge.startOptionalRun("25", "")
        wait_until(lambda: not self.bridge.busy and self.app.recording)
        self.app.poll_once()
        device = self.app.controller
        before_outputs, before_sp = list(device.disabled), list(device.sp)
        warning = "Target change not applied. Storage is unavailable; current targets remain active."
        result = self.app.state()
        result["target_update_rejected"] = warning
        warnings = []
        self.bridge.warningNotice.connect(warnings.append)
        previous_notices = len(self.notices)
        with patch.object(self.app, "update_targets", return_value=result), \
                patch.object(device, "set_output_disabled", wraps=device.set_output_disabled) as outputs:
            self.bridge.updateTargets("30", "")
            wait_until(lambda: not self.bridge.busy)
        outputs.assert_not_called()
        self.assertEqual(device.disabled, before_outputs)
        self.assertEqual(device.sp, before_sp)
        self.assertTrue(self.app.recording)
        self.assertTrue(self.app.control_owned)
        self.assertFalse(self.app.emergency.is_set())
        self.assertEqual(warnings[-1], warning)
        self.assertFalse(any("applied" in message.lower() for message, _ in self.notices[previous_notices:]))

    def test_native_state_exposes_fault_detail_and_reset_clears_live_error(self):
        # Drive one deterministic poll while the bridge keeps publishing state.
        self.app.done.set()
        self.bridge._sampling.join(timeout=2)
        self.bridge.startOptionalRun("25", "")
        wait_until(lambda: not self.bridge.busy and self.app.recording)
        device = self.app.controller
        original_read = device.read_snapshot
        failed = False
        detail = "Controller response timed out after 400 ms: no header"
        def fail_once():
            nonlocal failed
            if not failed:
                failed = True
                raise RuntimeError(detail)
            return original_read()
        with patch.object(device, "read_snapshot", side_effect=fail_once), self.assertLogs(level="ERROR"):
            self.app.poll_once()
        self.bridge.refresh_state()
        # An in-flight 500 ms UI refresh may publish the intermediate fault
        # before shutdown finishes. Wait for the completed stop observation.
        wait_until(lambda: "confirmed off" in (json.loads(self.bridge.stateJson).get("error") or "")
                   and json.loads(self.bridge.stateJson).get("safety", {}).get("reset_allowed"))
        state = json.loads(self.bridge.stateJson)
        self.assertTrue(state["safety"]["stop_confirmed"])
        self.assertTrue(state["safety"]["reset_allowed"])
        self.assertIn("confirmed off", state["error"])
        self.assertNotIn("state is unknown", state["error"])
        with patch.object(device, "set_output_disabled", wraps=device.set_output_disabled) as output_write:
            self.bridge.resetEmergency()
            wait_until(lambda: not self.bridge.busy and json.loads(self.bridge.stateJson).get("error") is None)
        output_write.assert_not_called()
        self.assertIn(detail, self.app.export_json(self.app.run["id"])["metadata"]["error"])

    def test_close_without_stop_confirmation_keeps_application_open(self):
        self.bridge._closing = True
        with patch.object(QMessageBox, "critical") as warning:
            self.bridge._finish("close", {"confirmed": False}, "")
        warning.assert_called_once()
        self.assertFalse(self.bridge._closed)
        self.assertFalse(self.bridge._closing)

    def test_override_verifies_fresh_off_readback_without_resuming_outputs(self):
        self.app.done.set()
        self.bridge._sampling.join(timeout=2)
        self.app.stop()
        device = self.app.controller
        self.app.error = "Previous fault"
        original_sp = list(device.sp)
        with patch.object(device, "read_snapshot", wraps=device.read_snapshot) as readback, \
                patch.object(device, "set_output_disabled", wraps=device.set_output_disabled) as outputs:
            self.bridge.overrideStopLock()
            wait_until(lambda: not self.bridge.busy and not self.app.emergency.is_set())
        self.assertGreaterEqual(readback.call_count, 1)
        outputs.assert_not_called()
        self.assertEqual(device.sp, original_sp)
        self.assertTrue(all(device.disabled))
        self.assertFalse(self.app.recording)
        self.assertFalse(self.app.control_owned)
        self.assertFalse(self.notices[-1][1])
        self.assertIn("Press Start", self.notices[-1][0])

    def test_override_refuses_stale_confirmation_or_failed_read(self):
        self.app.done.set()
        self.bridge._sampling.join(timeout=2)
        self.app.stop()
        device = self.app.controller
        # A cached safe-off result cannot authorize clearing the latch.
        device.disabled[0] = False
        with patch.object(device, "set_output_disabled", wraps=device.set_output_disabled) as outputs:
            self.bridge.overrideStopLock()
            wait_until(lambda: not self.bridge.busy)
        outputs.assert_not_called()
        self.assertTrue(self.app.emergency.is_set())
        self.assertTrue(self.notices[-1][1])
        device.disabled[0] = True
        with patch.object(device, "read_snapshot", side_effect=RuntimeError("No fresh controller response")):
            self.bridge.overrideStopLock()
            wait_until(lambda: not self.bridge.busy)
        self.assertTrue(self.app.emergency.is_set())
        self.assertTrue(self.notices[-1][1])
        self.assertIn("No fresh controller response", self.notices[-1][0])

    def test_stop_all_supersedes_override_while_fresh_read_is_pending(self):
        self.app.done.set()
        self.bridge._sampling.join(timeout=2)
        self.app.stop()
        device = self.app.controller
        entered, release = threading.Event(), threading.Event()
        original_read = device.read_snapshot
        def gated_read():
            if not entered.is_set():
                entered.set()
                release.wait(3)
            return original_read()
        try:
            with patch.object(device, "read_snapshot", side_effect=gated_read):
                self.bridge.overrideStopLock()
                wait_until(entered.is_set)
                self.bridge.emergencyStop()
                wait_until(lambda: self.app.pending_stops > 0)
                self.assertFalse(release.is_set(), "Stop All must reach its urgent worker while verification is pending")
                self.assertTrue(self.app.emergency.is_set())
                release.set()
                wait_until(lambda: not self.bridge.busy)
            self.assertTrue(self.app.emergency.is_set(), "A newer Stop All must retain its latch")
            self.assertFalse(self.app.recording)
            self.assertTrue(all(device.disabled))
        finally:
            release.set()

    def test_csv_export_reports_unsaved_buffer_without_stopping_control(self):
        self.app.done.set()
        self.bridge._sampling.join(timeout=2)
        self.bridge.startOptionalRun("25", "")
        wait_until(lambda: not self.bridge.busy and self.app.recording)
        run_id = self.app.run["id"]
        destination = Path(self.directory.name) / "buffered-export.csv"
        with patch.object(self.app, "ensure_run_saved", side_effect=OSError("2 samples still buffered")):
            self.bridge._submit("csv", lambda: self.bridge._write_export(run_id, "csv", destination))
            wait_until(lambda: not self.bridge.busy)
        self.assertFalse(destination.exists(), "An incomplete export must not be reported as saved")
        self.assertTrue(self.app.recording)
        self.assertTrue(self.app.control_owned)
        self.assertFalse(self.app.emergency.is_set())
        self.assertTrue(self.notices[-1][1])
        self.assertIn("buffered", self.notices[-1][0])

    def test_backup_recording_sources_are_protected_and_folder_is_accessible(self):
        backup = Path(self.directory.name) / "Recovery"
        backup.mkdir()
        self.app.recovery_dir = backup
        source = backup / "samples.csv"
        source.write_text("original recording", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "original recording"):
            self.bridge._write_export("unused", "csv", source)
        self.assertEqual(source.read_text(encoding="utf-8"), "original recording")
        self.bridge._cached["storage_location"] = str(backup)
        with patch("native.QDesktopServices.openUrl", return_value=True) as open_folder:
            self.bridge.openDataFolder()
        self.assertEqual(open_folder.call_args.args[0].toLocalFile(), str(backup).replace("\\", "/"))

    def test_auto_connect_blocks_start_and_never_falls_back_to_preview(self):
        app = Dashboard(Path(self.directory.name) / "auto-runs")
        gate = threading.Event()
        calls = []
        def fail_connection(data):
            calls.append(data)
            gate.wait(2)
            app.error = "Test connection unavailable"
            raise RuntimeError(app.error)
        app.connect_and_stop = fail_connection
        bridge = Backend(app, auto_connect=True)
        notices = []
        bridge.notice.connect(lambda message, error: notices.append((message, error)))
        try:
            self.assertTrue(bridge.busy)
            self.assertEqual(app.mode, "serial")
            self.assertFalse(app.connected)
            self.assertIsNone(app.controller)
            self.assertEqual(app.channels, [])
            bridge.startRun(25., 50.)
            self.assertFalse(app.recording)
            gate.set()
            wait_until(lambda: not bridge.busy)
            self.assertEqual(calls, [{"port": "AUTO"}])
            self.assertEqual(app.mode, "serial")
            self.assertFalse(app.connected)
            self.assertTrue(any(error and "Test connection unavailable" in message for message, error in notices))
        finally:
            gate.set()
            app.close()
            bridge.dispose()

    def test_explicit_preview_rejects_manual_hardware_connection(self):
        self.bridge.allow_hardware = False
        with patch.object(self.app, "connect") as connect:
            self.bridge.connectDevice("serial", "COM3", 9600, 1)
        connect.assert_not_called()
        self.assertEqual(self.app.mode, "simulation")
        self.assertTrue(self.notices[-1][1])

    def test_manual_serial_connection_uses_safe_off_path(self):
        result = self.app.state()
        result["safety"]["stop_confirmed"] = True
        with patch.object(self.app, "connect_and_stop", return_value=result) as connect_and_stop, patch.object(self.app, "connect") as read_only_connect:
            self.bridge.connectDevice("serial", "COM4", 19200, 2)
            wait_until(lambda: not self.bridge.busy)
        read_only_connect.assert_not_called()
        connect_and_stop.assert_called_once_with({"mode": "serial", "port": "COM4", "baudrate": 19200, "address": 2})

    def test_auto_retry_handles_missing_device_and_stale_connected_fault(self):
        self.app.mode = "serial"
        self.bridge._auto_connect_enabled = True
        for connected, lost in ((False, False), (True, True)):
            self.app.connected, self.app.connection_lost = connected, lost
            with patch.object(self.app, "connect_and_stop", return_value=self.app.state()) as connect:
                self.bridge._retry_connection()
                wait_until(lambda: not self.bridge.busy)
            connect.assert_called_once_with({"port": "AUTO", "baudrate": 9600, "address": 1})
        self.assertFalse(self.app.recording)
        self.assertFalse(self.app.control_owned)

    def test_auto_retry_does_not_run_during_recording_preview_or_close(self):
        self.bridge._auto_connect_enabled = True
        self.app.connected = False
        with patch.object(self.app, "connect_and_stop") as connect:
            self.bridge._retry_connection()  # Explicit preview mode.
            self.app.mode = "serial"
            self.app.recording = True
            self.bridge._retry_connection()
            self.app.recording = False
            self.bridge._closing = True
            self.bridge._retry_connection()
            self.bridge._closing = False
            self.bridge.allow_hardware = False
            self.bridge._retry_connection()
        connect.assert_not_called()

    def test_explicit_disconnect_suppresses_auto_retry(self):
        self.bridge._auto_connect_enabled = True
        with patch.object(self.app, "disconnect", return_value=self.app.state()):
            self.bridge.disconnectDevice()
            wait_until(lambda: not self.bridge.busy)
        self.app.connected = False
        self.app.mode = "serial"
        with patch.object(self.app, "connect_and_stop") as connect:
            self.bridge._retry_connection()
        connect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
