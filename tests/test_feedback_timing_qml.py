"""Live timing form tests against real QML and a recording-only bridge."""
import json
import os
from pathlib import Path
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app" / "qt_vendor"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QSG_RHI_BACKEND", "software")

try:
    from PySide6.QtCore import QCoreApplication, QEvent, QMetaObject, QObject, QPointF, Property, Qt, QUrl, Slot
    from PySide6.QtGui import QFontDatabase, QGuiApplication
    from PySide6.QtQml import QQmlComponent, QQmlEngine
    from PySide6.QtQuick import QQuickItem
    from PySide6.QtTest import QTest
except ImportError:
    QGuiApplication = None


if QGuiApplication is not None:
    class RecordingBridge(QObject):
        def __init__(self):
            super().__init__()
            self.calls = []
            self.stop_requests = 0
            self.state_payload = {}

        @Property(str, constant=True)
        def stateJson(self):
            return json.dumps(self.state_payload)

        @Property(str, constant=True)
        def portsJson(self):
            return "[]"

        @Property(bool, constant=True)
        def busy(self):
            return False

        @Slot()
        def refreshPorts(self):
            pass

        @Slot(str, str, str)
        def updateFeedbackTiming(self, heating, mist, dry):
            self.calls.append((heating, mist, dry))

        @Slot()
        def emergencyStop(self):
            self.stop_requests += 1


@unittest.skipIf(QGuiApplication is None, "Vendored PySide6 is unavailable")
class FeedbackTimingFormTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QGuiApplication.instance() or QGuiApplication([])
        for name in ("segoeui.ttf", "segoeuib.ttf", "segoeuil.ttf", "seguisb.ttf"):
            font = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / name
            if font.exists():
                QFontDatabase.addApplicationFont(str(font))

    @staticmethod
    def state(heating=10., mist=5., dry=10., revision=0, **extra):
        return dict(feedback_timing=dict(heating_steady_off_s=heating, humidifying_off_s=mist,
                                        drying_off_s=dry, revision=revision), **extra)

    def setUp(self):
        self.bridge = RecordingBridge()
        self.engine = QQmlEngine()
        self.engine.rootContext().setContextProperty("backend", self.bridge)
        self.component = QQmlComponent(self.engine, QUrl.fromLocalFile(str(ROOT / "app" / "qml" / "SettingsDrawer.qml")))
        self.assertFalse(self.component.isError(), "\n".join(error.toString() for error in self.component.errors()))
        self.drawer = self.component.createWithInitialProperties(dict(st=self.state(), hasBackend=True, running=True))
        self.assertIsNotNone(self.drawer, "\n".join(error.toString() for error in self.component.errors()))
        self.heating = self.drawer.findChild(QObject, "heatingOffField")
        self.mist = self.drawer.findChild(QObject, "humidifyingOffField")
        self.dry = self.drawer.findChild(QObject, "dryingOffField")
        self.apply_button = self.drawer.findChild(QObject, "applyFeedbackTiming")
        self.assertTrue(all(item is not None for item in (self.heating, self.mist, self.dry, self.apply_button)))
        self.invoke("loadTimingForm")

    def tearDown(self):
        self.drawer.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        del self.component, self.engine, self.bridge

    def invoke(self, method):
        self.assertTrue(QMetaObject.invokeMethod(self.drawer, method))

    def texts(self):
        return tuple(field.property("text") for field in (self.heating, self.mist, self.dry))

    def test_form_initializes_from_applied_values_on_open(self):
        self.assertEqual(self.texts(), ("10", "5", "10"))
        self.drawer.setProperty("st", self.state(12., 8., 25., revision=3))
        self.invoke("loadTimingForm")
        self.assertEqual(self.texts(), ("12", "8", "25"))
        self.assertFalse(self.apply_button.property("enabled"))

    def test_polling_does_not_replace_a_live_draft(self):
        self.heating.setProperty("text", "20")
        self.mist.setProperty("text", "15")
        for sequence in range(5):
            self.drawer.setProperty("st", self.state(revision=0, sample_sequence=sequence))
            self.assertEqual(self.texts(), ("20", "15", "10"))
        self.assertTrue(self.apply_button.property("enabled"))

    def test_apply_stays_pending_until_matching_revision_readback(self):
        self.heating.setProperty("text", "20")
        self.invoke("applyTiming")
        self.assertEqual(self.bridge.calls, [("20", "5", "10")])
        self.assertTrue(self.drawer.property("timingPending"))
        self.assertFalse(self.apply_button.property("enabled"))
        self.drawer.setProperty("st", self.state(sample_sequence=2))
        self.assertTrue(self.drawer.property("timingPending"))
        self.assertEqual(self.texts(), ("20", "5", "10"))
        self.drawer.setProperty("st", self.state(20., revision=1))
        self.assertFalse(self.drawer.property("timingPending"))
        self.assertFalse(self.drawer.property("timingError"))
        self.assertIn("Applied", self.drawer.property("timingMessage"))
        self.assertFalse(self.apply_button.property("enabled"))

    def test_new_edits_survive_acceptance_of_earlier_apply(self):
        self.heating.setProperty("text", "20")
        self.invoke("applyTiming")
        self.heating.setProperty("text", "25")
        self.drawer.setProperty("st", self.state(20., revision=1))
        self.assertEqual(self.texts(), ("25", "5", "10"))
        self.assertTrue(self.apply_button.property("enabled"))
        self.assertFalse(self.drawer.property("timingPending"))

    def test_reopening_during_pending_apply_keeps_submitted_draft(self):
        self.heating.setProperty("text", "20")
        self.invoke("applyTiming")
        self.invoke("loadTimingForm")
        self.assertEqual(self.texts(), ("20", "5", "10"))
        self.assertTrue(self.drawer.property("timingPending"))

    def test_timeout_keeps_draft_and_accepts_late_confirmation(self):
        self.heating.setProperty("text", "20")
        self.invoke("applyTiming")
        self.invoke("settleTiming")
        self.assertFalse(self.drawer.property("timingPending"))
        self.assertTrue(self.drawer.property("timingError"))
        self.assertEqual(self.texts(), ("20", "5", "10"))
        self.assertTrue(self.apply_button.property("enabled"))
        self.drawer.setProperty("st", self.state(20., revision=1))
        self.assertFalse(self.drawer.property("timingError"))
        self.assertIn("Applied", self.drawer.property("timingMessage"))

    def test_mismatched_readback_keeps_draft_without_false_success(self):
        self.heating.setProperty("text", "20")
        self.invoke("applyTiming")
        self.drawer.setProperty("st", self.state(18., revision=1))
        self.assertFalse(self.drawer.property("timingPending"))
        self.assertTrue(self.drawer.property("timingError"))
        self.assertEqual(self.texts(), ("20", "5", "10"))

    def test_ranges_and_backend_availability_prevent_invalid_submissions(self):
        for field, text in ((self.heating, "4"), (self.heating, "61"), (self.mist, "4"),
                            (self.mist, "121"), (self.dry, "9"), (self.dry, "301"), (self.heating, "")):
            with self.subTest(text=text):
                self.invoke("loadTimingForm")
                field.setProperty("text", text)
                self.assertFalse(self.apply_button.property("enabled"))
                self.invoke("applyTiming")
                self.assertFalse(self.bridge.calls)
        self.invoke("loadTimingForm")
        self.heating.setProperty("text", "20")
        self.drawer.setProperty("hasBackend", False)
        self.invoke("applyTiming")
        self.assertFalse(self.bridge.calls)

    def test_settings_and_stop_all_remain_reachable_together(self):
        # Load the real window using only a recording bridge, never native.py.
        self.bridge.state_payload = self.state(
            connected=True, recording=True, control_running=True, mode="simulation",
            run=dict(id="offline-preview", control_mode="hold", control_engine="software", setpoints=[45., 45., 80., 80.]),
            channels=[dict(channel=i + 1, pv=value, output=0., output_disabled=True, decimals=1)
                      for i, value in enumerate((45.25, 45.25, 60., 60.))],
            safety=dict(stop_confirmed=True),
            interlock=dict(operation="experiment", temperature=dict(phase="buffer", remaining_s=0., target=45., mean_pv=45.25,
                active_channel=None, control=dict(reason="pulse_wait")), humidity=dict(phase="buffer", remaining_s=42., target=80., mean_pv=60.,
                active_channel=None, control=dict(decision="native_prior_history_coast", response_status="observing",
                    native_startup_stage="thermal_observation", native_startup_remaining_s=42.))))
        component = QQmlComponent(self.engine, QUrl.fromLocalFile(str(ROOT / "app" / "qml" / "Main.qml")))
        self.assertFalse(component.isError(), "\n".join(error.toString() for error in component.errors()))
        window = component.create()
        self.assertIsNotNone(window, "\n".join(error.toString() for error in component.errors()))
        try:
            QTest.qWait(100)
            settings = window.findChild(QQuickItem, "settingsButton")
            stop = window.findChild(QQuickItem, "stopAllButton")
            drawer = window.findChild(QObject, "settingsDrawer")
            self.assertEqual(settings.property("text"), "Settings")
            centre = settings.mapToScene(QPointF(settings.width() / 2., settings.height() / 2.))
            QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier, centre.toPoint())
            QTest.qWait(250)
            self.assertTrue(drawer.property("visible"))
            self.assertFalse(drawer.property("modal"))
            self.assertEqual(drawer.findChild(QObject, "heatingOffField").property("text"), "10")
            preview = os.environ.get("BUFFER_UI_PREVIEW_DIR")
            if preview:
                destination = Path(preview)
                destination.mkdir(parents=True, exist_ok=True)
                self.assertTrue(window.grabWindow().save(str(destination / "settings-live-timing.png")))
            for width, height in ((1280, 900), (960, 640)):
                window.setWidth(width)
                window.setHeight(height)
                QTest.qWait(30)
                with self.subTest(width=width):
                    centre = stop.mapToScene(QPointF(stop.width() / 2., stop.height() / 2.))
                    self.assertTrue(0 <= centre.x() < width and 0 <= centre.y() < drawer.property("y"))
                    before = self.bridge.stop_requests
                    QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier, centre.toPoint())
                    self.assertEqual(self.bridge.stop_requests, before + 1)
        finally:
            window.hide()
            window.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


if __name__ == "__main__":
    unittest.main()
