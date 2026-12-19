"""Offline regression checks for the Windows student/lab distribution."""

import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from PySide6.QtWidgets import QApplication
from PySide6.QtGui import QImage
from archive_plot_data import read_plot
from archive_plot_view import ArchivePlots
from native import Backend, Dashboard, atomic_export
from run_artifacts import completed_run, save_run_trend

gui = QApplication.instance() or QApplication([])
gui.setQuitOnLastWindowClosed(False)


class ReportingTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(self.sandbox.cleanup)
        self.path = Path(self.sandbox.name)
        self.csv = self.path / "samples.csv"

    def wait_for(self, condition):
        deadline = time.monotonic() + 12
        while not condition() and time.monotonic() < deadline:
            gui.processEvents()
            time.sleep(0.012)
        self.assertTrue(condition())

    def test_no_automatic_output_on_stop_fault_or_incomplete_save(self):
        ok = dict(
            run=dict(id="one", status="stopped", samples=3),
            safety=dict(stop_confirmed=True),
        )
        self.assertEqual(completed_run(ok), "one")
        for k, v in dict(
            recording=True,
            control_running=True,
            storage_warning="full",
            error="fault",
            safety={},
            run=dict(status="emergency_stopped", samples=2, id="x"),
            storage_lost_samples=1,
            storage_buffered_samples=1,
        ).items():
            self.assertIsNone(completed_run(dict(ok, **{k: v})))

    def test_simulated_run_preserves_step_changes_and_gaps(self):
        self.csv.write_text(
            "mode,elapsed_s,temperature_mean,temperature_target,temperature_enabled\n"
            "simulation,0,25,31,true\nsimulation,1,26,32,true\n"
            "simulation,2,27,32,false\nsimulation,30,26,33,true\n"
        )
        p = read_plot(self.csv, "Demo")
        self.assertEqual(
            p["targets"][0], [(0, 31), (1, 32), (2, None), (2, None), (30, 33)]
        )
        self.assertTrue(p["simulation"])
        self.assertEqual(p["gaps"], [(2, 30)])
        self.assertEqual(p["targets"][1], [])

    def test_does_not_replace_existing_output(self):
        self.csv.write_text("Elapsed_s,Temperature_Mean_C\n0,15\n1,16\n")
        old = self.csv.read_bytes()
        png = save_run_trend(self.path)
        self.assertEqual(QImage(str(png)).size().toTuple(), (2400, 1500))
        png.write_bytes(b"user file")
        with self.assertRaises(FileExistsError):
            save_run_trend(self.path)
        self.assertEqual(png.read_bytes(), b"user file")
        self.assertEqual(old, self.csv.read_bytes())

    def test_duplicate_actuator_header_is_not_silently_accepted(self):
        self.csv.write_text("Elapsed_s,Temperature_Mean_C,Drying,DRYING\n0,15,Off,On\n")
        with self.assertRaisesRegex(ValueError, "more than one"):
            read_plot(self.csv, "Bad")

    def test_record_apply_stop_reopen_and_save(self):
        desk = Dashboard(self.path)
        bridge = Backend(desk, allow_hardware=False, auto_connect=False)
        plots = ArchivePlots(desk, atomic_export)
        notices = []
        plots.reportReady.connect(lambda text, failed: notices.append((text, failed)))
        bridge.recordingSaved.connect(plots.saveCompletedRun)
        try:
            self.wait_for(lambda: len(desk.channels) == 4)
            bridge.startControlRun("25", "45", "hold", "software")
            self.wait_for(lambda: desk.recording and not bridge.busy)
            run_id = desk.run["id"]
            bridge.updateTargets("26", "44")
            self.wait_for(lambda: desk.run["target_revision"] == 1 and not bridge.busy)
            self.wait_for(lambda: len(desk.samples) >= 3)
            bridge.stopRun()
            self.wait_for(lambda: not bridge.busy and not desk.recording)
            self.assertTrue(desk.stop_confirmed)
            for channel in desk.channels:
                self.assertTrue(channel["output_disabled"])
            self.assertEqual(desk.run["status"], "stopped")
            self.assertEqual(completed_run(desk.state()), run_id)
            self.wait_for(lambda: bool(notices))
            self.assertFalse(notices[0][1], notices)
            saved = (desk.run_path(run_id) / "trend.png").read_bytes()
            plots.plotRun(run_id)
            self.wait_for(lambda: plots.view.png is not None)
            self.assertEqual(plots.view.png, saved)
            self.assertTrue(plots.view.copy.isEnabled())
            self.assertFalse(bridge.allow_hardware)
            self.assertEqual(
                json.loads((desk.run_path(run_id) / "run.json").read_text())["mode"],
                "simulation",
            )
        finally:
            plots.dispose()
            desk.close()
            bridge.dispose()


if __name__ == "__main__":
    unittest.main()
