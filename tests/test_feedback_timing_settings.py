"""Operator timing settings use fake controllers and temporary storage only."""
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
from feedback_settings import DEFAULT_FEEDBACK_TIMING, validate_feedback_timing
from server import Dashboard
from test_dashboard import SpyController


class FeedbackTimingSettingsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data = Path(self.temp.name) / 'runs'
        self.app = Dashboard(self.data)
        self.device = SpyController()
        self.device.fixed_readings = [45., 45., 45., 45.]
        self.app.controller = self.device
        self.app._accept(self.device.read_snapshot())

    def tearDown(self):
        self.app.close()
        self.temp.cleanup()

    def values(self):
        return dict(heating_steady_off_s=15., humidifying_off_s=12., drying_off_s=20.)

    def test_validation_rejects_incomplete_unknown_nonfinite_and_below_floor(self):
        invalid = [None, {}, dict(DEFAULT_FEEDBACK_TIMING, unknown=10)]
        for name, bad in [('heating_steady_off_s', True), ('heating_steady_off_s', 4.9),
                          ('humidifying_off_s', float('nan')), ('humidifying_off_s', 'inf'),
                          ('drying_off_s', 9.9), ('drying_off_s', 301.)]:
            invalid.append(dict(DEFAULT_FEEDBACK_TIMING, **{name: bad}))
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_feedback_timing(value)
        self.assertEqual(validate_feedback_timing(dict(
            heating_steady_off_s='10', humidifying_off_s='5', drying_off_s='10')),
            DEFAULT_FEEDBACK_TIMING)

    def test_defaults_and_noop_have_stable_revision(self):
        before = self.app.state()['feedback_timing']
        self.assertEqual(before, dict(DEFAULT_FEEDBACK_TIMING, revision=0))
        self.app.update_feedback_timing(dict(DEFAULT_FEEDBACK_TIMING))
        self.assertEqual(self.app.feedback_timing_revision, 0)

    def test_live_apply_preserves_output_history_credit_and_off_clock(self):
        self.app.start(dict(setpoints=[45., 45., 55., 55.],
                            control_engine='software', control_mode='hold'))
        self.app.poll_once()
        self.device.writes.clear()
        pair = self.app.supervisor.pairs[0]
        control = pair.control
        control.last_transition = 123.
        control.integral = .27
        control.credit = .31
        history = copy.deepcopy(control.response_model.history)
        blocked = pair.blocked_until
        before_stop = self.app.stop_intent_revision
        result = self.app.update_feedback_timing(self.values())
        self.assertEqual(self.device.writes, [])
        self.assertTrue(self.app.recording)
        self.assertEqual(control.last_transition, 123.)
        self.assertEqual(control.integral, .27)
        self.assertEqual(control.credit, .31)
        self.assertEqual(control.response_model.history, history)
        self.assertEqual(pair.blocked_until, blocked)
        self.assertEqual(self.app.stop_intent_revision, before_stop)
        self.assertEqual(result['feedback_timing'], dict(self.values(), revision=1))
        self.assertEqual(self.app.run['feedback_timing_history'][-1]['values'], self.values())

    def test_saved_preferences_load_and_apply_to_next_start(self):
        self.app.update_feedback_timing(self.values())
        stored = json.loads((self.data / 'feedback-timing.json').read_text(encoding='utf-8'))
        self.assertEqual(stored['values'], self.values())
        another = Dashboard(self.data)
        try:
            self.assertEqual(another.feedback_timing, self.values())
            self.assertEqual(another.feedback_timing_revision, 1)
        finally:
            another.close()
        self.app.start(dict(setpoints=[45., 45., 55., 55.],
                            control_engine='software', control_mode='hold'))
        for pair in self.app.supervisor.pairs:
            for key, value in self.values().items():
                self.assertEqual(getattr(pair.control, key), value)
        self.assertEqual(self.app.run['feedback_timing'], dict(self.values(), revision=1))

    def test_persistence_failure_does_not_apply_or_publish_new_values(self):
        before = self.app.state()['feedback_timing']
        with patch('server.dump_json', side_effect=OSError('disk unavailable')):
            with self.assertRaises(OSError):
                self.app.update_feedback_timing(self.values())
        self.assertEqual(self.app.state()['feedback_timing'], before)

    def test_pending_stop_rejects_and_does_not_clear_stop_or_write_settings(self):
        self.app.emergency.set()
        self.app.pending_stops = 1
        try:
            with self.assertRaises(ValueError):
                self.app.update_feedback_timing(self.values())
            self.assertTrue(self.app.emergency.is_set())
            self.assertEqual(self.app.feedback_timing_revision, 0)
            self.assertFalse((self.data / 'feedback-timing.json').exists())
        finally:
            self.app.pending_stops = 0

    def test_invalid_saved_file_reports_warning_and_uses_current_defaults(self):
        (self.data / 'feedback-timing.json').write_text('{broken', encoding='utf-8')
        another = Dashboard(self.data)
        try:
            self.assertEqual(another.feedback_timing, DEFAULT_FEEDBACK_TIMING)
            self.assertIsNotNone(another.feedback_timing_warning)
        finally:
            another.close()


if __name__ == '__main__':
    unittest.main()
