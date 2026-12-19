"""CSV compatibility, acquisition gaps and bounded historical trends."""
import csv
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from archive_plot_data import read_plot


class ArchivePlotTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "sample with space.csv"

    def write(self, header, rows):
        with self.path.open("w", encoding="utf-8-sig", newline="") as output:
            writer = csv.writer(output)
            writer.writerow(header)
            writer.writerows(rows)

    def read(self, **options):
        return read_plot(self.path, "test run", **options)

    def test_operator_with_missing_series_and_time_gap(self):
        names = ["Time (ET)", "Elapsed_s", "Temperature_Mean_C", "Humidity_Mean_pctRH",
                 "Cooling", "Heating", "Drying", "Humidifying"]
        self.write(names, [
            ["2026-12-10T14:59:22-05:00", 0, 24.35, 33.15, "Off", "On", "Off", "On"],
            ["2026-12-10T14:59:23-05:00", 1, "", 33.17, "Off", "On", "Off", "Off"],
            ["2026-12-10T15:00:02-05:00", 40, 26.1, 33.22, "Off", "Off", "Off", "Off"],
        ])
        plot = self.read()
        self.assertEqual((plot["title"], plot["rows"]), ("test run", 3))
        self.assertEqual(plot["points"], [[0,24.35,33.15], [1,None,33.17],
                                         [40,26.1,None], [40,26.1,33.22]])

    def test_raw_paired_probes_global_and_individual_flags(self):
        self.write(["elapsed_s","pv1","pv2","pv3","pv4","valid","sensor_valid1","humidity_valid"],
                   [[1,19,21,49,51,"true",True,True], [2,19,21,49,51,True,False,True],
                    [3,19,21,49,51,False,True,True], [4,20,22,49,51,True,True,False]])
        self.assertEqual(self.read()["points"], [[1,20,50],[2,None,50],[3,None,None],[4,21,None]])

    def test_friendly_probe_only_file_utc_fallback_during_dst_reversal(self):
        self.write(["Time (ET)","CH1_Cooling_PV_C","CH2_Heating_PV_C"],
                   [["2026-11-01T01:59:59-04:00",20,22], ["2026-11-01T01:00:00-05:00",21,23]])
        self.assertEqual(self.read()["points"], [[0,21,None],[1,22,None]])

    def test_missing_mean_falls_back_only_to_two_valid_raw_probes(self):
        self.write(["timestamp","temperature_mean","humidity_mean","pv1","pv2"],
                   [["2026-12-10T17:00:01Z","nan",50,20,21],
                    ["2026-12-10T17:00:05Z","",51,21,22],
                    ["2026-12-10T17:00:09Z",81,52,"",82]])
        self.assertEqual(self.read()["points"], [[0,20.5,50],[4,21.5,51],[8,None,52]])

    def test_missing_timestamp_breaks_series(self):
        self.write(["elapsed_s","temperature_mean"],[[0,20],["",88],[1,21]])
        self.assertEqual(self.read()["points"],[[0,20,None],[1,None,None],[1,21,None]])

    def test_observed_interval_does_not_erase_acquisition_gap(self):
        self.write(["Elapsed_s","Sample_Interval_s","Temperature_Mean_C","Humidity_Mean_pctRH"],
                   [[1,1,20,50],[121,120,22,55]])
        self.assertEqual(self.read()["points"], [[1,20,50],[121,None,None],[121,22,55]])

    def test_snapshot_ignores_complete_rows_appended_later(self):
        self.write(["Elapsed_s", "Temperature_Mean_C"], [[0, 21]])
        size=self.path.stat().st_size
        with self.path.open("ab") as output:
            output.write(b"1,23\r\n")
        self.assertEqual(self.read(byte_limit=size)["points"], [[0,21,None]])
        self.assertEqual(self.read()["rows"], 2)

    def test_header_only_unsupported_and_all_invalid(self):
        for header,rows,message in [
                (["time", "stuff"],[[0,3]],"Elapsed_s"),
                (["Elapsed_s","other"],[[0,3]],"No chamber"),
                (["Elapsed_s","Temperature_Mean_C"],[],"No valid"),
                (["Elapsed_s","Temperature_Mean_C"],[[0,"not a number"]],"No valid"),
                (["Elapsed_s","elapsed_s","Temperature_Mean_C"],[[0,0,1]],"more than one"),
                (["Elapsed_s","Temperature_Mean_C"],[[1,20],[0,21]],"backward")]:
            with self.subTest(header=header, rows=rows):
                self.write(header,rows)
                with self.assertRaisesRegex(ValueError,message):
                    self.read()

    def test_long_recording_preserves_both_extrema_and_series_break(self):
        n=50000
        self.write(["elapsed_s","temperature_mean","humidity_mean"],
                   ((i, 85 if i==16453 else (-2 if i==1999 else i%10),
                     "" if 18000<=i<18300 else (92 if i==20020 else 47)) for i in range(n)))
        result=self.read()
        pts=result["points"]
        self.assertEqual(result["rows"], n)
        self.assertLess(len(pts),9000)
        self.assertEqual((pts[0][0],pts[-1][0]),(0,n-1))
        self.assertTrue(any(row[1]==85 for row in pts))
        self.assertTrue(any(row[1]==-2 for row in pts))
        self.assertTrue(any(row[2]==92 for row in pts))
        self.assertTrue(any(row[2] is None and row[1] is not None for row in pts))
        self.assertEqual([row[0] for row in pts],sorted(row[0] for row in pts))


if __name__ == "__main__":
    unittest.main()
