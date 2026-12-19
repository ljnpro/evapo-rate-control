import csv
import io
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from operator_export import HEADERS, operator_csv


def export_rows(records):
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=records[0], lineterminator="\r\n")
    writer.writeheader()
    writer.writerows(records)
    data = operator_csv(stream.getvalue())
    assert data.startswith(b"\xef\xbb\xbf")
    return list(csv.DictReader(io.StringIO(data.decode("utf-8-sig"))))


def sample():
    return dict(timestamp="2026-12-10T19:59:22.527+00:00", elapsed_s="46.459", valid="True",
                pv1="24.4", pv2="24.3", pv3="32.5", pv4="33.8",
                temperature_mean="24.35000000001", humidity_mean="33.15",
                temperature_valid="True", humidity_valid="True",
                disabled1="True", output1="99", reported_on1="False",
                disabled2="False", output2="36", reported_on2="True",
                disabled3="False", output3="0", reported_on3="False",
                disabled4="False", output4="100", reported_on4="True")


class OperatorExportTests(unittest.TestCase):
    def test_simultaneous_heat_and_mist(self):
        first = sample()
        next_row = dict(first, elapsed_s="47.466", reported_on4="False", disabled4="True")
        rows = export_rows([first, next_row])
        self.assertEqual(tuple(rows[0]), HEADERS)
        self.assertEqual(list(rows[0].values()), ["2026-12-10T14:59:22.527-05:00", "46.459", "24.35", "33.15", "Off", "On", "Off", "On"])
        self.assertEqual(rows[1]["Humidifying"], "Off")  # stale 100%, but disabled

    def test_invalid_sample_retains_time_and_unknown_outputs(self):
        row = export_rows([dict(sample(), valid="False")])[0]
        self.assertTrue(row["Time (ET)"])
        self.assertEqual(list(row.values())[2:], ["", "", "Unknown", "Unknown", "Unknown", "Unknown"])
        data = "timestamp,pv1,pv2,disabled1,output1\n2026-12-10T19:00:00Z,25,25,True,0\n"
        unknown = list(csv.DictReader(io.StringIO(operator_csv(data).decode("utf-8-sig"))))[0]
        self.assertEqual((unknown["Temperature_Mean_C"], unknown["Cooling"]), ("", "Unknown"))

    def test_missing_or_conflicting_readback_never_becomes_off(self):
        readings = dict(sample(), disabled2="", output3="-1", reported_on1="True", reported_on4="")
        row = export_rows([readings])[0]
        self.assertEqual(list(row.values())[4:], ["Unknown"] * 4)
        readings = dict(sample(), temperature_valid="", sensor_valid3="False", humidity_mean="59")
        self.assertEqual(list(export_rows([readings])[0].values())[2:4], ["", ""])
        readings = dict(sample(), pv1="", pv4="NaN")
        self.assertEqual(list(export_rows([readings])[0].values())[2:4], ["", ""])

    def test_older_schema_uses_paired_probes_and_two_registers(self):
        data = "timestamp,elapsed_s,valid,pv1,pv2,pv3,pv4,disabled1,output1,disabled2,output2\n2026-07-01T16:12:01Z,1.02,True,21,22,45,46,False,0,False,75\n"
        row = list(csv.DictReader(io.StringIO(operator_csv(data).decode("utf-8-sig"))))[0]
        self.assertEqual(list(row.values()), ["2026-07-01T12:12:01.000-04:00", "1.02", "21.5", "45.5", "Off", "On", "Unknown", "Unknown"])

    def test_clock_dst_invalid_and_partial_files(self):
        rows = export_rows([dict(sample(), timestamp=instant) for instant in (
            "2026-11-01T05:30:00Z", "2026-11-01T06:30:00Z", "2026-11-01T01:30:00")])
        self.assertEqual([r["Time (ET)"] for r in rows], ["2026-11-01T01:30:00.000-04:00", "2026-11-01T01:30:00.000-05:00", ""])
        with self.assertRaisesRegex(ValueError, "no CSV data"):
            operator_csv("")
        self.assertEqual(operator_csv("timestamp,valid\r\n").decode("utf-8-sig"), ",".join(HEADERS) + "\r\n")
        row = list(csv.DictReader(io.StringIO(operator_csv("timestamp,elapsed_s,valid,pv1,pv2\n2026-11-01T05:30:00Z,1.25,True,25").decode("utf-8-sig"))))[0]
        self.assertEqual((row["Elapsed_s"], row["Temperature_Mean_C"], row["Cooling"]), ("1.25", "", "Unknown"))


if __name__ == "__main__":
    unittest.main()
