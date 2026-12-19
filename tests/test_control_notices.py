"""Exercise warning presentation with real QML and a hardware-free bridge."""
import json
import os
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app" / "qt_vendor"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QSG_RHI_BACKEND", "software")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPointF, Qt, QUrl
from PySide6.QtGui import QFontDatabase, QGuiApplication
from PySide6.QtQml import QQmlComponent, QQmlEngine
from PySide6.QtQuick import QQuickItem
from PySide6.QtTest import QTest
from test_feedback_timing_qml import RecordingBridge


class ControlNoticeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QGuiApplication.instance() or QGuiApplication([])
        for name in ("segoeui.ttf", "segoeuib.ttf", "segoeuil.ttf", "seguisb.ttf", "consola.ttf"):
            font = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / name
            if font.exists():
                QFontDatabase.addApplicationFont(str(font))

    def setUp(self):
        self.engine = QQmlEngine()
        script = (ROOT / "app/qml/ControlWarnings.js").read_text(encoding="utf-8")
        result = self.engine.evaluate(script.replace(".pragma library", ""))
        self.assertFalse(result.isError(), result.toString())

    def tearDown(self):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        del self.engine

    def present(self, text, prefix="Humidity"):
        result = self.engine.evaluate("JSON.stringify(present(%s,%s))" % (json.dumps(text), json.dumps(prefix)))
        self.assertFalse(result.isError(), result.toString())
        return json.loads(result.toString())

    def test_temperature_history_keeps_caution_and_details(self):
        raw = "Collecting paired temperature history before unconfirmed mist correction"
        notice = self.present(raw)
        self.assertFalse(notice["advisory"])
        self.assertIn("temperature probes",notice["line"])
        self.assertEqual(notice["detail"], "Humidity · " + raw)

    def test_observation_is_short_but_full_diagnostics_remain_available(self):
        raw = "Response is unconfirmed; collecting output response [OBS-RAW1 now=204.71 cg=0 ENV90=c1 IFF=e0]"
        notice = self.present(raw)
        self.assertEqual(notice["line"], "Humidity · Observing output response")
        self.assertTrue(notice["advisory"])
        self.assertEqual(notice["detail"], "Humidity · " + raw)

    def test_actionable_and_unknown_warnings_are_never_downgraded(self):
        for warning in ("Enabled output is not responding", "Response remains unconfirmed after bounded corrections; inspect the actuator before retrying",
                        "No verified drying progress; correction paused", "Sensor disagreement", "Unexpected actuator condition"):
            with self.subTest(warning=warning):
                notice = self.present(warning + " [OBS-RAW1 now=42]")
                self.assertFalse(notice["advisory"])
                self.assertEqual(notice["line"], "Humidity · " + warning)
        self.assertFalse(self.present("Response is unconfirmed; collecting output response", "")["advisory"])

    def test_unrecognized_or_nontrailing_diagnostics_are_not_removed(self):
        for warning in ("Unknown [OBS-RAW2 now=42]", "Unknown [OBS-RAW1 now=42", "Unknown [OBS-RAW1 now=42] then a fault"):
            with self.subTest(warning=warning):
                self.assertEqual(self.present(warning)["message"], warning)

    @staticmethod
    def state(raw):
        return dict(connected=True, recording=True, control_running=True, mode="simulation",
            run=dict(id="notice-preview", control_mode="hold", control_engine="software", setpoints=[55., 55., 50., 50.]),
            channels=[dict(id=i + 1, pv=value, output=100. if i == 1 else 0., output_disabled=i != 1, decimals=1)
                      for i, value in enumerate((30.0, 30.2, 56.7, 56.9))],
            safety=dict(stop_confirmed=False),
            interlock=dict(operation="experiment", temperature=dict(phase="active", remaining_s=0., target=55., mean_pv=30.1, active_channel=2, control={}),
                humidity=dict(phase="buffer", remaining_s=0., target=50., mean_pv=56.8, active_channel=None,
                              control=dict(warning=raw))))

    def test_details_are_selectable_stable_and_stop_all_remains_reachable(self):
        raw = "Response is unconfirmed; collecting output response [OBS-RAW1 now=204.71 " + "IFF=e0/r0/md0 " * 150 + "]"
        bridge = RecordingBridge()
        bridge.state_payload = self.state(raw)
        self.engine.rootContext().setContextProperty("backend", bridge)
        component = QQmlComponent(self.engine, QUrl.fromLocalFile(str(ROOT / "app/qml/Main.qml")))
        self.assertFalse(component.isError(), "\n".join(e.toString() for e in component.errors()))
        window = component.create()
        self.assertIsNotNone(window, "\n".join(e.toString() for e in component.errors()))
        try:
            QTest.qWait(120)
            notice = window.findChild(QQuickItem, "controlNotice")
            toggle = window.findChild(QQuickItem, "controlNoticeToggle")
            details = window.findChild(QObject, "controlNoticeDetails")
            stop = window.findChild(QQuickItem, "stopAllButton")
            self.assertEqual(notice.property("summary"), "Humidity · Observing output response")
            self.assertLess(notice.height(), 75)
            for width, height in ((1280, 900), (960, 640)):
                window.setWidth(width)
                window.setHeight(height)
                QTest.qWait(30)
                notice.setProperty("expanded", False)
                QTest.qWait(20)
                output = os.environ.get("CONTROL_NOTICE_PREVIEW_DIR")
                if output:
                    Path(output).mkdir(parents=True, exist_ok=True)
                    self.assertTrue(window.grabWindow().save(str(Path(output) / f"notice-{width}.png")))
                centre = toggle.mapToScene(QPointF(toggle.width() / 2., toggle.height() / 2.))
                QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier, centre.toPoint())
                QTest.qWait(30)
                self.assertTrue(notice.property("expanded"))
                self.assertEqual(details.property("text"), "Humidity · " + raw)
                self.assertTrue(details.property("readOnly"))
                self.assertTrue(details.property("selectByMouse"))
                self.assertLess(notice.height(), 295)
                stop_centre = stop.mapToScene(QPointF(stop.width() / 2., stop.height() / 2.))
                self.assertTrue(0 < stop_centre.x() < width and 0 < stop_centre.y() < 90,
                                f"Stop All centre {stop_centre} outside {width}x{height}")
                if output:
                    self.assertTrue(window.grabWindow().save(str(Path(output) / f"notice-{width}-details.png")))
            # Updating only raw counters must not disrupt text selection/copy.
            current = self.state(raw.replace("204.71", "205.92"))
            window.setProperty("st", current)
            QTest.qWait(30)
            self.assertEqual(details.property("text"), "Humidity · " + raw)
            refresh = window.findChild(QQuickItem, "controlNoticeRefresh")
            centre = refresh.mapToScene(QPointF(refresh.width() / 2., refresh.height() / 2.))
            QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier, centre.toPoint())
            QTest.qWait(30)
            self.assertIn("205.92", details.property("text"))
            current["control_warning"] = "Controller settings restoration is unconfirmed"
            window.setProperty("st", current)
            QTest.qWait(30)
            self.assertFalse(notice.property("advisory"))
            self.assertTrue(notice.property("summary").startswith("Controller settings restoration is unconfirmed"))
            current["interlock"]["humidity"]["control"]["warning"] = "Enabled output is not responding [OBS-RAW1 now=206]"
            window.setProperty("st", current)
            QTest.qWait(30)
            self.assertIn("Enabled output is not responding", notice.property("summary"))
            self.assertIn("Enabled output is not responding", details.property("text"))
            self.assertEqual(bridge.calls, [])
            self.assertEqual(bridge.stop_requests, 0)
        finally:
            window.hide()
            window.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


if __name__ == "__main__":
    unittest.main()
