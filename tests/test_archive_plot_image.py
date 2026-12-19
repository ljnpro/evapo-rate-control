import os
import sys
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication

from archive_plot_image import (CANVAS_SIZE, PLOT_X_BOUNDS, PLOT_Y_BOUNDS, STATE_Y_BOUNDS, INK, TEAL,
                                STATE_ON, STATE_OFF, render_plot_png, time_domain)
from archive_plot_states import StateTimeline


class ArchivePlotImageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def image(self, points, title="Example – 试验", states=None):
        image = QImage.fromData(render_plot_png({"title": title, "points": points, "states": states}), "PNG")
        self.assertEqual((image.width(), image.height()), CANVAS_SIZE)
        self.assertEqual(image.text("Title"), title)
        self.assertGreater(image.dotsPerMeterX(), 11000)
        return image

    def has_trace(self, image, x, panel, color):
        top, bottom = PLOT_Y_BOUNDS[panel]
        expected = QColor(color)
        for y in range(top+2, bottom-1):
            if image.pixelColor(x, y) == expected:
                return True
        return False

    def test_independent_missing_values_break_only_the_missing_series(self):
        image = self.image([[0, 25, 45], [1, 25, 45], [2, None, 45],
                            [3, 25, 45], [4, 25, 45]])
        midpoint = round(sum(PLOT_X_BOUNDS)/2)
        self.assertFalse(self.has_trace(image, midpoint, 0, INK))
        self.assertTrue(self.has_trace(image, midpoint, 1, TEAL))

    def test_one_valid_sample_is_visible_in_each_panel(self):
        self.assertEqual(time_domain([[12, 25, 45]]), (11.5, 12.5))
        image = self.image([[12,25,45]])
        midpoint = round(sum(PLOT_X_BOUNDS)/2)
        self.assertTrue(self.has_trace(image, midpoint, 0, INK))
        self.assertTrue(self.has_trace(image, midpoint, 1, TEAL))

    def test_single_valid_channel_is_still_exportable(self):
        image = self.image([[0, 24, None],[7200, 24, None]])
        midpoint = round(sum(PLOT_X_BOUNDS)/2)
        self.assertTrue(self.has_trace(image, midpoint, 0, INK))
        self.assertFalse(self.has_trace(image, midpoint, 1, TEAL))

    def test_export_shows_isolated_mist_pulse_and_leaves_unobserved_intervals_blank(self):
        timeline = StateTimeline(["Cooling", "Heating", "Drying", "Humidifying"])
        for t in range(10):
            timeline.append(t, ["Off", "On", "Off", "On" if t == 3 else "Off"], valid=True)
        timeline.append(32, ["Off", "On", "Off", "Off"], valid=True)
        image = self.image([[0,25,50],[9,25,50],[32,None,None],[32,25,50]], states=timeline)
        def pixel(t, row):
            x = PLOT_X_BOUNDS[0] + round(t / 32 * (PLOT_X_BOUNDS[1] - PLOT_X_BOUNDS[0] - 1))
            y = round(sum(STATE_Y_BOUNDS[row]) / 2)
            return image.pixelColor(x,y)
        self.assertEqual(pixel(3,3), QColor(STATE_ON))  # one observed ON sample
        self.assertEqual(pixel(3,2), QColor(STATE_OFF))
        self.assertEqual(pixel(3,1), QColor(STATE_ON))
        self.assertEqual(pixel(17,1), QColor("white"))  # 23-second acquisition gap
        self.assertEqual(pixel(17,3), QColor("white"))

    def test_all_missing_data_returns_a_useful_error(self):
        with self.assertRaisesRegex(ValueError, "No temperature or humidity"):
            render_plot_png({"title": "unreadable", "points": [[1,None,None],[2,float("nan"),None]]})
        with self.assertRaisesRegex(ValueError, "usable time"):
            time_domain([[None,24,55]])


if __name__ == "__main__":
    unittest.main()
