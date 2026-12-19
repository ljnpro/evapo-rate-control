"""Closed-loop session integration using a delayed local thermal-model fixture.

No hardware access. The plant is a synthetic model fitted to the 70 C record;
these tests validate software composition, not physical controller performance.
"""
from collections import deque
import copy
import csv
import math
from pathlib import Path
import statistics
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from server import Dashboard, SimulationController
from interlock import InterlockSupervisor


class DelayedPlantController(SimulationController):
    def __init__(self, clock):
        super().__init__()
        self.clock = clock
        self.last = clock()
        self.value = 67.5
        self.sp = [70., 70., 40., 20.]
        self.hy = [3., 2., 1., 1.]
        self.latch = [False] * 4
        self.delay = deque([(0., 0.)] * 6)
        self.heat = self.cool = 0.
        self.writes = []

    def _outputs(self):
        readings = [self.value - .2, self.value + .2, 49., 51.]
        outputs = []
        for i, value in enumerate(readings):
            if i in (0, 2):
                if value >= self.sp[i] + self.hy[i]:
                    self.latch[i] = True
                elif value <= self.sp[i]:
                    self.latch[i] = False
            else:
                if value <= self.sp[i] - self.hy[i]:
                    self.latch[i] = True
                elif value >= self.sp[i]:
                    self.latch[i] = False
            outputs.append(100 if self.latch[i] and not self.disabled[i] else 0)
        return readings, outputs

    def read_snapshot(self):
        now = self.clock()
        for _ in range(round(now - self.last)):
            _, outputs = self._outputs()
            self.delay.append((outputs[1] / 100., outputs[0] / 100.))
            heat_in, cool_in = self.delay.popleft()
            self.heat += (1 - math.exp(-1 / 7)) * (heat_in - self.heat)
            self.cool += (1 - math.exp(-1 / 8)) * (cool_in - self.cool)
            self.value += -.095794 - .0153196 * (self.value - 70) + .137126 * self.heat - .2 * self.cool
        self.last = now
        readings, outputs = self._outputs()
        params = self.read_parameters()
        return [dict(id=i+1, pv=round(readings[i], 1), sp=self.sp[i], output=outputs[i],
                     output_disabled=self.disabled[i], alarm_disabled=False, alarm=0,
                     decimals=1, parameters=params[i]) for i in range(4)]

    def set_setpoint(self, channel, value):
        offset = (channel - 1) // 2 * 2
        assert all(self.disabled[offset:offset+2]), "Parameter write while pair active"
        self.writes.append((self.clock(), "sp", channel, value))
        super().set_setpoint(channel, value)

    def set_hysteresis(self, channel, value):
        self.writes.append((self.clock(), "hy", channel, value))
        return super().set_hysteresis(channel, value)

    def set_output_disabled(self, channel, disabled):
        if not disabled:
            opposite = channel + 1 if channel % 2 else channel - 1
            assert self.disabled[opposite - 1], "Opposite directions overlap"
        self.writes.append((self.clock(), "out", channel, disabled))
        super().set_output_disabled(channel, disabled)
        return self.read_snapshot()


class ControlSystemTests(unittest.TestCase):
    def run_engine(self, engine, *, jitter=False):
        clock_value = [1000.]
        clock = lambda: clock_value[0]
        def timed_supervisor(**kwargs):
            return InterlockSupervisor(clock=clock, **kwargs)
        with tempfile.TemporaryDirectory() as directory, patch("server.time.monotonic", side_effect=clock), \
                patch("server.InterlockSupervisor", side_effect=timed_supervisor):
            dashboard = Dashboard(directory)
            controller = DelayedPlantController(clock)
            dashboard.controller = controller
            dashboard._accept(controller.read_snapshot())
            before = copy.deepcopy(controller.read_parameters())
            try:
                dashboard.start(dict(control_mode="hold", control_engine=engine,
                                     setpoints=[70., 70., None, None]))
                self.assertEqual(controller.sp[:2], [69., 71.])
                self.assertEqual(controller.hy, [.1, .1, 1., 1.])
                # Keep samples in the normal bounded retry queue during the
                # accelerated virtual run, then flush the real CSV at Stop.
                with patch.object(dashboard, "_retry_storage_locked"):
                    for index in range(1200):
                        clock_value[0] += 2 if jitter and index % 4 == 0 else 1
                        dashboard.poll_once()
                        self.assertTrue(dashboard.recording, dashboard.error)
                        self.assertTrue(all(controller.disabled[2:]))
                writes_before_stop = list(controller.writes)
                dashboard.stop(False)
                self.assertTrue(dashboard.stop_confirmed)
                self.assertTrue(all(controller.disabled))
                self.assertEqual(controller.hy, [p["hy"] for p in before])
                self.assertEqual(controller.sp, [70., 70., 40., 20.])
                rows = dashboard.export_json(dashboard.run["id"])["samples"]
                self.assertGreaterEqual(len(rows), 1200)
                steady = [r for r in rows if 600 <= r["elapsed_s"] < 1199]
                temperatures = [r["temperature_mean"] for r in steady]
                expected = 70. if engine == "software" else 69.8
                self.assertLess(abs(statistics.mean(temperatures) - expected), .35)
                self.assertLess(max(temperatures) - min(temperatures), 1.)
                self.assertTrue(all(r["temperature_target"] == 70 for r in rows))
                self.assertTrue(all(r["control_engine"] == engine for r in rows))
                self.assertTrue(all(r["time_zone"] == "America/New_York" for r in rows))
                self.assertTrue(all(r["sp1"] == 69 and r["sp2"] == 71 for r in steady))
                for r in steady:
                    self.assertEqual(r["reported_on2"], not r["disabled2"] and r["output2"] > 0)
                    self.assertFalse(r["reported_on1"] and r["reported_on2"])
                    self.assertFalse(r["commanded_on1"] and r["commanded_on2"])
                self.assertTrue(all(w[0] == 1000 for w in writes_before_stop if w[1] in ("hy", "sp")))
                basis = {r["temperature_feedback_basis"] for r in steady}
                self.assertEqual(basis, {"pair_mean" if engine == "software" else "channel"})
                return statistics.mean(temperatures)
            finally:
                dashboard.close()

    def test_average_and_channel_engines_keep_separate_sources_through_full_session(self):
        mean_controlled = self.run_engine("software")
        channel_controlled = self.run_engine("classic")
        self.assertGreater(mean_controlled - channel_controlled, .1)

    def test_irregular_polling_does_not_turn_duty_into_hardware_sp_chatter(self):
        self.run_engine("software", jitter=True)


if __name__ == "__main__":
    unittest.main()
