"""Controller state lanes use the original sample rows, independent of plot thinning."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from archive_plot_states import StateTimeline, UNKNOWN, OFF, ON


COMPACT = ["Elapsed_s", "Cooling", "Heating", "Drying", "Humidifying"]


class ArchiveActuatorTests(unittest.TestCase):
    def test_percent_does_not_override_disable_or_confirm_a_request(self):
        timeline = StateTimeline(["disabled1","output1","reported_on1","disabled2","output2","reported_on2",
                                  "disabled3","output3","reported_on3","commanded_on4"])
        timeline.append(0, ["True","72","False","False","0","False","False","55","True","True"], valid=True)
        self.assertEqual(timeline.at(0), ("Off","Off","On","Unknown"))
        timeline.append(1, ["False","100","False","False","120","True","True","0","True","True"], valid=True)
        self.assertEqual(timeline.at(1), ("Unknown",)*4)

    def test_long_run_one_mist_pulse_survives_bucketing(self):
        timeline = StateTimeline(COMPACT)
        for i in range(20_000):
            timeline.append(i, ["","Off","On","Off", "On" if i==1721 else "Off"], valid=True)
        strips = timeline.pixel_bins(0,19_999,100)
        self.assertEqual(set(strips[0]),{OFF})
        self.assertEqual(set(strips[1]),{ON})
        self.assertEqual(sum(v==ON for v in strips[3]),1)
        self.assertEqual(strips[3][round(1721/19_999*99)],ON)
        self.assertEqual(timeline.nearest_time(1720.8),1721)
        self.assertIsNone(timeline.nearest_time(-1))
        self.assertEqual(timeline.at(1721)[3],"On")
        self.assertEqual(timeline.at(1722)[3],"Off")
        self.assertEqual(timeline.at(1721.5)[3],"Unknown")
        self.assertEqual(timeline.at(-.1),("Unknown",)*4)

    def test_unparseable_time_or_gap_and_unknown_are_not_bridged(self):
        timeline=StateTimeline(COMPACT)
        for t in [1,2,3]:
            timeline.append(t, ["","Off","On","Off","Off"],valid=True)
        timeline.break_before_next()
        timeline.append(6,["","Off","On","Off","Off"],valid=True)
        timeline.append(7,["","On","On","On","On"],valid=False)
        timeline.append(28,["","Off","On","Off","Off"],valid=True)
        strip=timeline.pixel_bins(0,29,30)[1]
        self.assertEqual(list(strip[:8]),[UNKNOWN,ON,ON,ON,UNKNOWN,UNKNOWN,ON,UNKNOWN])
        self.assertTrue(all(x==UNKNOWN for x in strip[7:28]))
        self.assertEqual(strip[28],ON)
        self.assertEqual(timeline.at(5),("Unknown",)*4)
        self.assertEqual(timeline.at(7),("Unknown",)*4)
        self.assertEqual(timeline.at(14),("Unknown",)*4)
        self.assertIsNone(timeline.nearest_time(14))
        self.assertIsNone(timeline.nearest_time(5))

    def test_friendly_full_and_raw_legacy(self):
        full = StateTimeline(["CH2_Heating_Output_Disabled", "CH2_Heating_Output_pct", "CH2_Heating_Reported_On",
                              "CH4_Humidifying_Output_Disabled", "CH4_Humidifying_Output_pct", "CH4_Humidifying_Reported_On"])
        full.append(46.459, ["False","36","True","False","100","True"],valid=True)
        full.append(47.466, ["False","34","True","True","0","False"],valid=True)
        self.assertEqual(full.at(46.459),("Unknown","On","Unknown","On"))
        self.assertEqual(full.at(47.466),("Unknown","On","Unknown","Off"))
        old=StateTimeline(["disabled2","output2"])
        old.append(0,["False","36"],valid=True)
        self.assertEqual(old.at(0),("Unknown","On","Unknown","Unknown"))
        old.append(1,["False",""],valid=True)
        self.assertEqual(old.at(1),("Unknown",)*4)
        absent=StateTimeline(["elapsed_s","temperature_mean","commanded_on2"])
        self.assertFalse(absent.available)

    def test_unknown_and_duplicate_elapsed(self):
        timeline=StateTimeline(COMPACT)
        timeline.append(0,["","Off","On","Unknown",""],valid=True)
        timeline.append(0,["","Off","Unknown","On","On"],valid=True)
        self.assertEqual(timeline.at(0),("Off","Unknown","On","On"))
        self.assertEqual([lane[0] for lane in timeline.pixel_bins(-.5,.5,1)], [OFF,ON,ON,ON])
        self.assertEqual([list(s) for s in timeline.pixel_bins(10,20,4)], [[0]*4]*4)

    def test_viewport_without_inrange_samples(self):
        timeline=StateTimeline(COMPACT)
        for t in [1,12]:
            timeline.append(t,["","On","Off","Unknown","Off"],valid=True)
        stripe=timeline.pixel_bins(4,6,5)
        self.assertEqual(list(stripe[0]), [ON]*5)
        self.assertEqual(list(stripe[1]), [OFF]*5)
        self.assertEqual(list(stripe[2]), [UNKNOWN]*5)


if __name__ == "__main__":
    unittest.main()
