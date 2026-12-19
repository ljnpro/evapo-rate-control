"""Offline runtime checks of the shipped QML readout; no controller is loaded."""
import math
import os
from pathlib import Path
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app" / "qt_vendor"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QSG_RHI_BACKEND", "software")

try:
    from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPointF, QUrl
    from PySide6.QtGui import QFontDatabase, QGuiApplication
    from PySide6.QtQml import QQmlComponent, QQmlEngine, QQmlExpression, qmlContext
    from PySide6.QtQuick import QQuickWindow
    from PySide6.QtTest import QTest
except ImportError:
    QGuiApplication = None


@unittest.skipIf(QGuiApplication is None, "Vendored PySide6 is unavailable")
class BufferReadoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QGuiApplication.instance() or QGuiApplication([])
        # Windows' offscreen plugin does not discover system fonts itself.
        for name in ("segoeui.ttf", "segoeuib.ttf", "segoeuil.ttf", "seguisb.ttf"):
            font = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / name
            if font.exists():
                QFontDatabase.addApplicationFont(str(font))
        cls.engine = QQmlEngine()
        cls.component = QQmlComponent(cls.engine, QUrl.fromLocalFile(str(ROOT / "app" / "qml" / "Readout.qml")))
        if cls.component.isError():
            raise AssertionError("\n".join(error.toString() for error in cls.component.errors()))

    def readout(self, *, humidity=False, pair=None, **properties):
        state = dict(phase="buffer", remaining_s=0., target=45., mean_pv=45.25,
                     active_channel=None, control={})
        state.update(pair or {})
        initial = dict(title="Humidity" if humidity else "Temperature", unit="%RH" if humidity else "°C",
                       running=True, pair=state, chA=3 if humidity else 1, chB=4 if humidity else 2,
                       infoA=dict(available=True, fresh=True), infoB=dict(available=True, fresh=True))
        initial.update(properties)
        item = self.component.createWithInitialProperties(initial)
        self.assertIsNotNone(item, "\n".join(error.toString() for error in self.component.errors()))
        self.addCleanup(self.release, item)
        return item

    def test_idle_in_hold_does_not_imply_target_reached(self):
        item = self.readout(humidity=True, runMode="hold", pair=dict(phase="idle",target=50.,mean_pv=33.))
        self.assertFalse(item.property("holding"))
        self.assertEqual(item.property("statusText"), "Monitoring")

    @staticmethod
    def release(item):
        item.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

    @staticmethod
    def startup(stage="observation", seconds=None, reason="temperature_motion"):
        return dict(decision="native_prior_history_coast", response_status="observing",
                    native_startup_stage=stage, native_startup_remaining_s=seconds,
                    native_startup_wait_reason=reason)

    def test_startup_decay_counts_down_from_host_state(self):
        item = self.readout(humidity=True, pair=dict(control=self.startup("decay", 905.1)))
        self.assertEqual(item.property("statusText"), "Settling 15:06")
        self.assertIn("earlier humidification", item.property("statusDetail"))
        item.setProperty("pair", dict(phase="buffer", remaining_s=0., target=50., mean_pv=40.,
                                      active_channel=None, control=self.startup("decay", 903.9)))
        self.assertEqual(item.property("statusText"), "Settling 15:04")

    def test_startup_observations_have_no_false_countdown(self):
        for remaining in (None, 0., -1., math.nan, math.inf):
            with self.subTest(remaining=remaining):
                item = self.readout(humidity=True, pair=dict(control=self.startup(seconds=remaining)))
                self.assertEqual(item.property("statusText"), "Observing")
                self.assertIn("temperature to settle", item.property("statusDetail"))
                self.assertIn("no fixed countdown", item.property("statusDetail"))

    def test_thermal_startup_shows_only_the_live_in_band_timer(self):
        for seconds, expected in ((None, "Observing"), (0., "Observing"), (60., "Observing 01:00"),
                                  (29.1, "Observing 00:30"), (.1, "Observing 00:01")):
            with self.subTest(seconds=seconds):
                item = self.readout(humidity=True, pair=dict(control=self.startup("thermal_observation", seconds)))
                self.assertEqual(item.property("statusText"), expected)
                self.assertIn("both temperature probes", item.property("statusDetail"))
                self.assertIn("1.5 °C", item.property("statusDetail"))
                self.assertIn("60 continuous seconds", item.property("statusDetail"))
                self.assertIn("restarts", item.property("statusDetail"))

    def test_startup_ready_metadata_cannot_override_an_ordinary_control_phase(self):
        item = self.readout(humidity=True, pair=dict(control=self.startup("ready", 60.)))
        self.assertEqual(item.property("statusText"), "Observing")
        self.assertNotIn("temperature probes", item.property("statusDetail"))

    def test_startup_observation_reasons_are_operator_language(self):
        for reason, expected in (("observation_history", "30 seconds"),
                                 ("observation_gap", "uninterrupted"),
                                 ("humidity_output_not_off", "humidifier is off"),
                                 ("humidity_rising", "stop rising"),
                                 ("startup_history_unavailable", "stable temperature and humidity")):
            with self.subTest(reason=reason):
                item = self.readout(humidity=True, pair=dict(control=self.startup(reason=reason)))
                self.assertIn(expected, item.property("statusDetail"))
                self.assertNotIn(reason, item.property("statusDetail"))

    def test_real_buffer_interval_survives_observation_and_pulse_wait(self):
        for humidity, control in ((True, self.startup()),
                                  (False, dict(reason="pulse_wait")),
                                  (False, dict(response_status="observing", coast_remaining_s=40.))):
            with self.subTest(humidity=humidity, control=control):
                item = self.readout(humidity=humidity, pair=dict(remaining_s=7.2, control=control))
                self.assertEqual(item.property("statusText"), "Buffer 00:08")

    def test_zero_or_unknown_generic_buffer_is_waiting(self):
        for remaining in (None, 0., -1., math.nan, math.inf):
            with self.subTest(remaining=remaining):
                item = self.readout(pair=dict(remaining_s=remaining))
                self.assertEqual(item.property("statusText"), "Waiting")
                self.assertIn("no fixed countdown", item.property("statusDetail"))

    def test_positive_buffer_rounds_up_including_subsecond_waits(self):
        for remaining, text in ((65., "Buffer 01:05"), (.1, "Buffer 00:01")):
            with self.subTest(remaining=remaining):
                self.assertEqual(self.readout(pair=dict(remaining_s=remaining)).property("statusText"), text)

    def test_temperature_pulse_wait_is_regulation(self):
        for reason in ("pulse_wait", "temperature_pulse_wait"):
            with self.subTest(reason=reason):
                item = self.readout(pair=dict(control=dict(reason=reason)))
                self.assertEqual(item.property("statusText"), "Regulating")
                self.assertIn("between correction pulses", item.property("statusDetail"))

    def test_regulation_requires_running_enabled_fresh_temperature_context(self):
        for properties in (dict(running=False), dict(humidity=True),
                           dict(infoA=dict(available=True, fresh=False)),
                           dict(pair=dict(target=None)), dict(pair=dict(active_channel=1))):
            with self.subTest(properties=properties):
                options = dict(properties)
                state = dict(control=dict(reason="pulse_wait"))
                state.update(options.pop("pair", {}))
                item = self.readout(pair=state, **options)
                self.assertEqual(item.property("statusText"), "Waiting")

    def test_fault_off_reached_and_active_phases_keep_their_status(self):
        for phase, expected in (("fault", "Fault"), ("disabled", "Off"), ("reached", "Reached"),
                                ("heating", "Heating"), ("cooling", "Cooling"),
                                ("drying", "Drying"), ("humidifying", "Humidifying")):
            with self.subTest(phase=phase):
                state = dict(phase=phase, control=dict(self.startup(), reason="pulse_wait"))
                self.assertEqual(self.readout(humidity=True, pair=state).property("statusText"), expected)

    def test_transition_precedence_and_fault_exclusions(self):
        for phase, expected in (("buffer", "Changing target"), ("heating", "Changing target"),
                                ("fault", "Fault"), ("disabled", "Off")):
            with self.subTest(phase=phase):
                item = self.readout(pair=dict(phase=phase, control=dict(reason="pulse_wait")),
                                    transitionStatus="Changing target", transitionDetail="Waiting for the new target to settle.")
                self.assertEqual(item.property("statusText"), expected)
                if phase in ("buffer", "heating"):
                    self.assertEqual(item.property("statusDetail"), "Waiting for the new target to settle.")

    def test_no_response_keeps_precedence_over_waits_and_transition(self):
        item = self.readout(pair=dict(remaining_s=10., control=dict(response_status="unconfirmed", reason="pulse_wait")),
                            transitionStatus="Changing target")
        self.assertEqual(item.property("statusText"), "No response")

    def test_response_observation_uses_only_real_coast_time(self):
        for remaining, expected in ((0., "Observing"), (None, "Observing"), (.2, "Settling 00:01"), (14., "Settling 00:14")):
            with self.subTest(remaining=remaining):
                item = self.readout(pair=dict(control=dict(response_status="observing", coast_remaining_s=remaining)))
                self.assertEqual(item.property("statusText"), expected)

    def test_passive_wait_tooltip_remains_available_on_hover(self):
        item = self.readout(humidity=True, pair=dict(control=self.startup("thermal_observation", 0.)))
        window = QQuickWindow()
        window.setGeometry(0, 0, 420, 180)
        item.setParentItem(window.contentItem())
        item.setWidth(380)
        item.setX(20)
        item.setY(20)
        try:
            window.show()
            QTest.qWait(30)
            button = item.findChild(QObject, "readoutStatus")
            help_area = item.findChild(QObject, "readoutStatusHelp")
            self.assertFalse(button.property("enabled"))
            centre = help_area.mapToScene(QPointF(help_area.width() / 2., help_area.height() / 2.))
            QTest.mouseMove(window, centre.toPoint())
            QTest.qWait(650)
            visible = QQmlExpression(qmlContext(help_area), help_area, "ToolTip.visible")
            text = QQmlExpression(qmlContext(help_area), help_area, "ToolTip.text")
            self.assertEqual(visible.evaluate(), (True, False))
            self.assertIn("both temperature probes", text.evaluate()[0])
        finally:
            item.setParentItem(None)
            window.hide()
            window.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


if __name__ == "__main__":
    unittest.main()
