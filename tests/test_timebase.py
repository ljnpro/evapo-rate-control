import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from timebase import DISPLAY_TIME_ZONE, eastern_iso


class RecordingTimeTests(unittest.TestCase):
    def test_confirmed_run_matches_eastern_afternoon(self):
        self.assertEqual(DISPLAY_TIME_ZONE, "America/New_York")
        self.assertEqual(eastern_iso("2026-10-29T19:10:43.075+00:00"), "2026-10-29T15:10:43.075-04:00")

    def test_dst_offsets_disambiguate_repeated_hour(self):
        self.assertEqual(eastern_iso("2026-11-01T05:30:00Z"), "2026-11-01T01:30:00.000-04:00")
        self.assertEqual(eastern_iso("2026-11-01T06:30:00Z"), "2026-11-01T01:30:00.000-05:00")
        self.assertEqual(eastern_iso("2026-03-08T06:59:59Z"), "2026-03-08T01:59:59.000-05:00")
        self.assertEqual(eastern_iso("2026-03-08T07:00:00Z"), "2026-03-08T03:00:00.000-04:00")

    def test_naive_local_time_is_not_silently_assumed(self):
        with self.assertRaises(ValueError):
            eastern_iso("2026-10-29T15:10:43")


if __name__ == "__main__":
    unittest.main()
