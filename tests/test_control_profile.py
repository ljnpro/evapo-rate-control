"""Device-profile and session tests; simulation only, no serial port is opened."""
import copy
import csv
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
import server
from control_profile import ProfileError, device_identity, plan_profile, verify_profile
from server import Dashboard, SimulationController, read_json


TARGETS = dict(setpoints=[70., 70., 50., 50.], control_mode="hold", control_engine="software")


def apply_plan(channels, profile):
    result = copy.deepcopy(channels)
    for i, channel in enumerate(result):
        channel["parameters"]["hy"] = profile["hysteresis"][i]
        if profile["operating_setpoints"][i] is not None:
            channel["sp"] = profile["operating_setpoints"][i]
            channel["parameters"]["sp"] = channel["sp"]
    return result


class ProfilePlanningTests(unittest.TestCase):
    def setUp(self):
        self.channels = SimulationController().read_snapshot()
        for channel, pv, hy in zip(self.channels, (69.9, 70.1, 48., 52.3), (3., 2., 1., 1.)):
            channel["pv"] = pv
            channel["parameters"]["hy"] = hy

    def plan(self, engine="software", targets=None, **kwargs):
        return plan_profile(self.channels, targets or TARGETS["setpoints"], engine,
                            mode="serial", address=1, **kwargs)

    def test_two_engines_have_identical_actuator_profile_and_distinct_feedback(self):
        classic, software = self.plan("classic"), self.plan("software")
        self.assertEqual(classic["operating_setpoints"], [69., 71., 45., 55.])
        self.assertEqual(classic["operating_setpoints"], software["operating_setpoints"])
        self.assertEqual(classic["hysteresis"], [.1, .1, .2, .2])
        self.assertEqual(classic["hysteresis"], software["hysteresis"])
        self.assertEqual((classic["feedback_basis"], software["feedback_basis"]), ("channel", "pair_mean"))
        self.assertEqual(classic["original_hysteresis"], [3., 2., 1., 1.])

    def test_unused_groups_are_not_written_and_legacy_preserves_all_hy(self):
        planned = self.plan(targets=[70., 70., None, None])
        self.assertEqual(planned["operating_setpoints"], [69., 71., None, None])
        self.assertEqual(planned["hysteresis"], [.1, .1, 1., 1.])
        legacy = self.plan("legacy")
        self.assertEqual(legacy["operating_setpoints"], TARGETS["setpoints"])
        self.assertEqual(legacy["changed_hysteresis_channels"], [])

    def test_sensor_gap_margin_is_quantized_and_bounded(self):
        self.channels[0]["pv"], self.channels[1]["pv"] = 69.7, 70.3
        self.assertEqual(self.plan()["headroom"]["temperature"], 1.)
        self.channels[0]["pv"], self.channels[1]["pv"] = 69., 71.
        self.assertEqual(self.plan()["headroom"]["temperature"], 1.7)
        self.channels[0]["pv"], self.channels[1]["pv"] = 66., 74.
        capped = self.plan()
        self.assertEqual(capped["headroom"]["temperature"], 2.)
        self.assertTrue(capped["authority"]["temperature"]["authority_limited"])
        self.assertEqual(capped["authority"]["temperature"]["needed_headroom"], 4.7)
        self.assertTrue(capped["warnings"])

    def test_operating_limits_are_checked_without_clipping(self):
        for values in ([0., 0., None, None], [70., 70., 99., 99.]):
            with self.assertRaisesRegex(ProfileError, "outside"):
                self.plan(targets=values)
        self.channels[1]["parameters"]["psh"] = 70.5
        with self.assertRaisesRegex(ProfileError, "CH2"):
            self.plan()

    def test_existing_pid_direction_and_decimal_precision_are_not_reconfigured(self):
        for key, value in (("p", 3.), ("cool", 1)):
            changed = copy.deepcopy(self.channels)
            changed[1]["parameters"][key] = value
            with self.assertRaises(ProfileError):
                plan_profile(changed, TARGETS["setpoints"], "software", mode="serial", address=1)
        self.channels[1]["decimals"] = 0
        with self.assertRaisesRegex(ProfileError, "precision"):
            self.plan()

    def test_original_hy_survives_new_engine_and_externally_changed_hy_is_rejected(self):
        first = self.plan()
        first.update(run_id="first", original_run_id="first")
        self.channels = apply_plan(self.channels, first)
        first = verify_profile(first, self.channels)
        second = self.plan("classic", previous_profile=first)
        self.assertEqual(second["original_hysteresis"], [3., 2., 1., 1.])
        self.assertEqual(second["original_run_id"], "first")
        self.assertEqual(second["changed_hysteresis_channels"], [])
        self.channels[1]["parameters"]["hy"] = .4
        with self.assertRaisesRegex(ProfileError, "changed outside"):
            self.plan(previous_profile=first)

    def test_partial_prepared_write_can_recover_from_original_or_planned_hy(self):
        first = self.plan()
        self.channels[0]["parameters"]["hy"] = .1
        second = self.plan(previous_profile=first)
        self.assertEqual(second["original_hysteresis"], [3., 2., 1., 1.])
        self.assertEqual(second["changed_hysteresis_channels"], [2, 3, 4])

    def test_apply_retains_unchanged_pair_operating_sp_despite_new_sensor_gap(self):
        first = self.plan()
        self.channels = apply_plan(self.channels, first)
        first = verify_profile(first, self.channels)
        self.channels[0]["pv"], self.channels[1]["pv"] = 60., 80.
        updated = self.plan(targets=[70., 70., 55., 55.], previous_profile=first, changed_pairs={"humidity"})
        self.assertEqual(updated["operating_setpoints"], [69., 71., 50., 60.])
        self.assertEqual(updated["headroom"]["temperature"], 1.)

    def test_verification_rejects_unrelated_parameter_or_sp_mutations(self):
        first = self.plan()
        actual = apply_plan(self.channels, first)
        actual[0]["parameters"]["sc"] = .2
        with self.assertRaisesRegex(RuntimeError, "outside SP/HY"):
            verify_profile(first, actual)
        actual = apply_plan(self.channels, first)
        actual[1]["sp"] = 70.
        with self.assertRaisesRegex(RuntimeError, "SP readback"):
            verify_profile(first, actual)

    def restored_history(self):
        profile = self.plan()
        profile.update(status="verified", run_id="previous", original_run_id="previous")
        profile["restoration"] = dict(status="restored", output_disable_confirmed=True,
                                      completed_at="2026-10-30T00:00:00+00:00",
                                      readback=copy.deepcopy(self.channels))
        return profile

    def test_benign_parameter_change_adopts_baseline_only_after_verified_restore(self):
        history = self.restored_history()
        self.channels[0]["parameters"]["al"] = 301.
        planned = self.plan(previous_profile=history)
        self.assertEqual(planned["original_hysteresis"], [3., 2., 1., 1.])
        self.assertEqual(planned["baseline_adoption"]["previous_run_id"], "previous")
        self.assertIsNone(planned["original_run_id"])
        self.assertNotEqual(planned["identity"], history["identity"])
        with self.assertRaisesRegex(ProfileError, "verified restoration"):
            self.plan(previous_profile=history, changed_pairs={"temperature"})

    def test_baseline_adoption_refuses_partial_unknown_hy_and_status_only_proof(self):
        history = self.restored_history()
        self.channels[0]["parameters"]["al"] = 301.
        for status, proof in (("partial", True), ("skipped", True), ("restored", False)):
            invalid = copy.deepcopy(history)
            invalid["restoration"]["status"] = status
            if not proof:
                invalid["restoration"].pop("readback")
            with self.subTest(status=status, proof=proof), self.assertRaises(ProfileError):
                self.plan(previous_profile=invalid)
        self.channels[1]["parameters"]["hy"] = .1
        with self.assertRaises(ProfileError):
            self.plan(previous_profile=history)

    def test_new_baseline_still_revalidates_pid_direction_and_operating_limits(self):
        history = self.restored_history()
        saved = copy.deepcopy(self.channels)
        for key, value, message in (("p", 3., "P=0"), ("cool", 1, "direction"), ("psh", 70.5, "outside")):
            self.channels = copy.deepcopy(saved)
            self.channels[1]["parameters"][key] = value
            with self.subTest(key=key), self.assertRaisesRegex(ProfileError, message):
                self.plan(previous_profile=history)


class ProfileDevice(SimulationController):
    def __init__(self):
        super().__init__()
        self.hy = [3., 2., 1., 1.]
        self.readings = [60., 60.2, 40., 40.2]
        self.writes = []
        self.before_write = None
        self.fail_hy = None

    def _write(self, kind, channel, value):
        if self.before_write:
            self.before_write(kind, channel, value)
        self.writes.append((kind, channel, value))

    def read_snapshot(self):
        result = super().read_snapshot()
        for channel, pv in zip(result, self.readings):
            channel["pv"] = pv
        return result

    def set_setpoint(self, channel, value):
        offset = (channel - 1) // 2 * 2
        assert all(self.disabled[offset:offset + 2]), "SP changed while pair enabled"
        self._write("sp", channel, value)
        super().set_setpoint(channel, value)

    def set_hysteresis(self, channel, value):
        self._write("hy", channel, value)
        if self.fail_hy == channel:
            raise RuntimeError("Injected HY write failure")
        return super().set_hysteresis(channel, value)

    def set_output_disabled(self, channel, disabled):
        if not disabled:
            opposite = channel + 1 if channel % 2 else channel - 1
            assert self.disabled[opposite - 1], "Opposite channels enabled together"
        self._write("out", channel, disabled)
        return super().set_output_disabled(channel, disabled)


class ProfileSessionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.clock = 1000.
        self.time_patch = patch("server.time.monotonic", side_effect=lambda: self.clock)
        self.time_patch.start()
        self.primary = Path(self.temp.name) / "runs"
        self.backup = Path(self.temp.name) / "recovery"
        self.app = Dashboard(self.primary, recovery_dir=self.backup)
        self.app.supervisor.clock = lambda: self.clock
        # Profile transactions start from a known long-OFF in-memory fixture.
        self.app.supervisor.invalidate_output_off_proof()
        self.app.supervisor.restore_output_off_ages(dict.fromkeys(range(1, 5), 3600.))
        self.device = ProfileDevice()
        self.app.controller = self.device

    def tearDown(self):
        self.device.before_write = None
        self.app.close()
        self.time_patch.stop()
        self.temp.cleanup()

    def start(self, **changes):
        self.app.start(dict(TARGETS, **changes))

    def test_start_persists_original_profile_before_any_command_and_records_actual_sp(self):
        def durable(kind, channel, value):
            paths = self.app._metadata_paths()
            self.assertEqual(len(paths), 1)
            metadata = read_json(paths[0])
            self.assertEqual(metadata["hardware_profile"]["original_hysteresis"], [3., 2., 1., 1.])
            self.assertEqual(metadata["control_engine"], "software")
        self.device.before_write = durable
        self.start(setpoints=[70., 70., None, None])
        self.device.before_write = None
        self.assertEqual(self.device.hy, [.1, .1, 1., 1.])
        self.assertEqual(self.device.sp, [69., 71., 40., 20.])
        self.assertEqual(self.app.run["setpoints"], [70., 70., None, None])
        self.assertEqual(self.app.run["hardware_profile"]["status"], "verified")
        self.assertEqual(self.app.run["target_history"][0]["operating_setpoints"], [69., 71., None, None])
        self.app.poll_once()
        self.app.stop(False)
        rows = self.app.export_json(self.app.run["id"])["samples"]
        self.assertEqual(rows[0]["temperature_target"], 70.)
        self.assertEqual(rows[0]["sp2"], 71.)
        self.assertEqual(rows[0]["hy2"], .1)
        self.assertIn("timestamp_eastern", rows[0])
        self.assertEqual(rows[0]["time_zone"], "America/New_York")
        self.assertTrue(all(row["control_engine"] == "software" for row in rows))
        self.assertIsInstance(rows[-1]["reported_on2"], bool)

    def test_explicit_classic_uses_same_profile_and_keeps_engine_immutable(self):
        self.start(control_engine="classic")
        self.assertEqual(self.device.sp, [69., 71., 45., 55.])
        self.assertEqual(self.app.run["control_basis"], "channel")
        before = list(self.device.writes)
        with self.assertRaisesRegex(ValueError, "control engine"):
            self.app.update_targets(dict(TARGETS))
        self.assertEqual(self.device.writes, before)

    def test_panel_parameter_baseline_adoption_is_durable_and_logged_on_new_start(self):
        self.start()
        previous_run = self.app.run["id"]
        self.app.stop(False)
        self.app.override_stop_lock()
        original_parameters = self.device.read_parameters
        def edited_panel():
            parameters = original_parameters()
            parameters[0]["al"] = 301.
            return parameters
        with patch.object(self.device, "read_parameters", side_effect=edited_panel):
            self.start()
            profile = self.app.run["hardware_profile"]
            self.assertEqual(profile["baseline_adoption"]["previous_run_id"], previous_run)
            self.assertEqual(profile["original_run_id"], self.app.run["id"])
            self.assertTrue(any("baseline adopted" in event["message"] for event in self.app.events))
            saved = read_json(self.app.run_path(self.app.run["id"]) / "run.json")
            self.assertEqual(saved["hardware_profile"]["baseline_adoption"], profile["baseline_adoption"])
            self.app.stop(False)

    def test_diagnostic_csv_roundtrip_preserves_real_interlock_strings_bools_and_nulls(self):
        self.start(setpoints=[70., 70., None, None])
        self.app.poll_once()
        self.clock += 1
        self.device.readings = [67., 71., 40., 40.2]
        original_snapshot = self.device.read_snapshot
        def zero_reported_power():
            channels = original_snapshot()
            channels[1]["output"] = 0
            return channels
        with patch.object(self.device, "read_snapshot", side_effect=zero_reported_power):
            self.app.poll_once()
        actual = self.app.supervisor.snapshot(self.clock)["temperature"]["control"]
        self.assertEqual(actual["output_block_reason"], "device_ceiling")
        self.assertTrue(actual["authority_limited"])
        exported = self.app.export_json(self.app.run["id"])["samples"]
        row = exported[-1]
        new_fields = ("feedback_selection_reason", "output_block_reason", "authority_limited",
                      "authority_margin", "local_output_pv", "local_operating_sp", "local_hysteresis",
                      "identification_allowed", "temperature_trend_per_s", "temperature_trend_span_s",
                      "identification_gate_reason", "drying_feedback_observed",
                      "dry_available_on_s", "dry_available_duty", "dry_authority_observed",
                      "dry_pump_rest_remaining_s", "feedback_integral_learning",
                      "dry_load_following", "dry_load_integral_floor", "dry_load_progress_refills",
                      "dry_load_on_remaining_s", "dry_load_budget_exhausted", "dry_load_total_powered_s")
        for field in new_fields:
            with self.subTest(field=field):
                expected = actual[field]
                if field in ("feedback_selection_reason", "output_block_reason", "identification_gate_reason") and expected == "":
                    expected = None
                self.assertEqual(row[f"temperature_{field}"], expected)
        self.assertIs(row["temperature_authority_limited"], True)
        self.assertIs(row["temperature_identification_allowed"], True)
        self.assertIs(row["temperature_feedback_conflict"], False)
        self.assertIsNone(row["temperature_temperature_trend_per_s"])
        self.assertIsNone(exported[0]["temperature_output_block_reason"])
        self.assertIsNone(row["humidity_output_block_reason"])
        with (self.app.run_path(self.app.run["id"]) / "samples.csv").open(encoding="utf-8-sig", newline="") as stream:
            csv_row = list(csv.DictReader(stream))[-1]
        self.assertEqual(csv_row["temperature_authority_limited"], "True")
        self.assertEqual(csv_row["temperature_feedback_conflict"], "False")
        self.assertEqual(csv_row["temperature_output_block_reason"], "device_ceiling")
        self.assertEqual(csv_row["temperature_temperature_trend_per_s"], "")
        json.dumps(row, allow_nan=False)

    def test_classic_feedback_conflict_and_selection_reason_reach_export(self):
        self.device.readings = [72., 68., 40., 40.2]
        self.start(setpoints=[70., 70., None, None], control_engine="classic")
        self.app.poll_once()
        actual = self.app.supervisor.snapshot(self.clock)["temperature"]["control"]
        row = self.app.export_json(self.app.run["id"])["samples"][-1]
        self.assertTrue(actual["feedback_conflict"])
        self.assertIs(row["temperature_feedback_conflict"], True)
        self.assertEqual(row["temperature_feedback_selection_reason"], "heating_only_experiment")
        self.assertEqual(row["temperature_feedback_channel"], 2)
        self.assertEqual(row["temperature_feedback_pv"], 68.)
        self.assertEqual(row["temperature_feedback_basis"], "channel")

    def test_live_apply_changes_only_selected_pair_and_records_new_operating_sp(self):
        self.start()
        self.app.poll_once()
        humidity_before = self.device.disabled[2:]
        before = len(self.device.writes)
        self.app.update_targets(dict(TARGETS, setpoints=[71., 71., 50., 50.]))
        self.assertTrue(all(channel in (1, 2) for _, channel, _ in self.device.writes[before:]))
        self.assertEqual(self.device.disabled[2:], humidity_before)
        self.assertEqual(self.device.sp, [70., 72., 45., 55.])
        self.assertEqual(self.app.run["target_revision"], 1)
        self.assertEqual(self.app.run["target_history"][-1]["hardware_profile"]["original_hysteresis"], [3., 2., 1., 1.])

    def test_add_group_persists_new_hy_intent_before_writes_and_remove_all_keeps_recording(self):
        self.start(setpoints=[70., 70., None, None])
        self.app.poll_once()
        def durable(kind, channel, value):
            metadata = read_json(self.app.run_path(self.app.run["id"]) / "run.json")
            pending = metadata["target_update_pending"]
            self.assertEqual(pending["hardware_profile"]["hysteresis"], [.1, .1, .2, .2])
            self.assertEqual(pending["hardware_profile"]["original_hysteresis"], [3., 2., 1., 1.])
        self.device.before_write = durable
        self.app.update_targets(TARGETS)
        self.device.before_write = None
        self.assertEqual(self.device.hy, [.1, .1, .2, .2])
        self.app.update_targets(dict(TARGETS, setpoints=[None] * 4))
        self.assertTrue(self.app.recording)
        self.assertEqual(self.app.run["operating_setpoints"], [None] * 4)
        self.assertTrue(all(self.device.disabled))

    def test_invalid_headroom_rejects_live_edit_without_stopping_existing_run(self):
        self.start()
        self.app.poll_once()
        before, outputs = list(self.device.writes), list(self.device.disabled)
        result = self.app.update_targets(dict(TARGETS, setpoints=[70., 70., 99., 99.]))
        self.assertIn("target_update_rejected", result)
        self.assertEqual(self.device.writes, before)
        self.assertEqual(self.device.disabled, outputs)
        self.assertTrue(self.app.recording)
        self.assertFalse(self.app.emergency.is_set())
        self.assertEqual(self.app.run["target_revision"], 0)

    def test_both_intent_stores_unavailable_preserve_old_targets_and_outputs(self):
        self.start()
        self.app.poll_once()
        before, outputs = list(self.device.writes), list(self.device.disabled)
        original_dump = server.dump_json
        def locked(path, metadata):
            if metadata.get("target_update_pending", {}).get("status") == "pending":
                raise PermissionError("Both intent stores locked")
            return original_dump(path, metadata)
        with patch("server.dump_json", side_effect=locked):
            result = self.app.update_targets(dict(TARGETS, setpoints=[71., 71., 50., 50.]))
        self.assertIn("target_update_rejected", result)
        self.assertEqual(self.device.writes, before)
        self.assertEqual(self.device.disabled, outputs)
        self.assertEqual(self.app.run["setpoints"], TARGETS["setpoints"])
        self.assertEqual(self.app.run["operating_setpoints"], [69., 71., 45., 55.])

    def test_partial_hy_failure_stops_all_and_preserves_recoverable_originals(self):
        self.start(setpoints=[70., 70., None, None])
        self.device.fail_hy = 4
        with self.assertRaisesRegex(RuntimeError, "HY write failure"):
            self.app.update_targets(TARGETS)
        self.assertTrue(self.app.stop_confirmed)
        self.assertTrue(all(self.device.disabled))
        metadata = read_json(self.app.run_path(self.app.run["id"]) / "run.json")
        self.assertEqual(metadata["target_update_pending"]["hardware_profile"]["original_hysteresis"], [3., 2., 1., 1.])
        self.device.fail_hy = None
        self.app.override_stop_lock()
        self.start()
        self.assertEqual(self.device.hy, [.1, .1, .2, .2])
        self.assertEqual(self.app.run["hardware_profile"]["original_hysteresis"], [3., 2., 1., 1.])

    def test_original_baseline_survives_engine_switch_and_com_port_change(self):
        self.start()
        first = self.app.run["id"]
        self.app.stop(False)
        self.app.override_stop_lock()
        self.app.port = "COM19"
        self.start(control_engine="classic")
        self.assertEqual(self.app.run["hardware_profile"]["original_run_id"], first)
        self.assertEqual(self.app.run["hardware_profile"]["original_hysteresis"], [3., 2., 1., 1.])
        self.assertEqual(self.device.hy, [.1, .1, .2, .2], "Classic must not restore legacy HY")

    def test_external_hy_change_and_unreadable_history_prevent_start_without_writes(self):
        self.start()
        self.app.stop(False)
        self.app.override_stop_lock()
        self.device.hy[1] = .4
        before = list(self.device.writes)
        with self.assertRaisesRegex(ProfileError, "changed outside"):
            self.start()
        self.assertEqual(self.device.writes, before)
        self.device.hy[1] = .1
        with patch("server.read_json", side_effect=PermissionError("Profile history locked")):
            with self.assertRaisesRegex(ProfileError, "history could not be verified"):
                self.start()
        self.assertEqual(self.device.writes, before)

    def test_start_backup_contains_originals_before_first_device_mutation(self):
        original_mkdir = Path.mkdir
        def locked(path, *args, **kwargs):
            if path.parent == self.primary:
                raise PermissionError("Primary run directory is locked")
            return original_mkdir(path, *args, **kwargs)
        def check(kind, channel, value):
            markers = list(self.backup.glob("*/recovery.json"))
            self.assertEqual(len(markers), 1)
            saved = self.app._verify_recovery(markers[0].parent)
            self.assertEqual(saved["hardware_profile"]["original_hysteresis"], [3., 2., 1., 1.])
        self.device.before_write = check
        with patch.object(Path, "mkdir", locked):
            self.start()
        self.device.before_write = None
        self.assertTrue(self.app.run["storage_using_backup"])
        self.app.stop(False)
        self.app.override_stop_lock()
        self.start(control_engine="classic")
        self.assertEqual(self.app.run["hardware_profile"]["original_hysteresis"], [3., 2., 1., 1.])

    def test_stop_during_hy_write_prevents_any_subsequent_setpoint_or_enable(self):
        def interrupt(kind, channel, value):
            if kind == "hy" and channel == 1:
                self.app.latch_stop("User stop during preparation")
        self.device.before_write = interrupt
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            self.start()
        self.assertTrue(all(self.device.disabled))
        self.assertFalse(any(kind == "sp" or (kind == "out" and not value) for kind, _, value in self.device.writes))
        saved = read_json(self.app._metadata_paths()[0])
        self.assertEqual(saved["hardware_profile"]["original_hysteresis"], [3., 2., 1., 1.])

    def test_parameter_read_communication_failure_is_not_misclassified_as_storage(self):
        self.start()
        self.app.poll_once()
        with patch.object(self.device, "read_parameters", side_effect=OSError("Controller link lost")):
            with self.assertRaisesRegex(RuntimeError, "Controller link lost"):
                self.app.update_targets(dict(TARGETS, setpoints=[71., 71., 50., 50.]))
        self.assertTrue(self.app.emergency.is_set())
        self.assertTrue(all(self.device.disabled))

    def test_large_sensor_gap_warns_and_never_automatically_stops_or_rewrites_sp(self):
        self.device.readings = [56., 64., 40., 40.2]
        self.start()
        self.assertEqual(self.device.sp[:2], [68., 72.])
        self.assertIn("sensor gap", self.app.state()["control_warning"])
        self.assertTrue(self.app.recording)
        original_sp_writes = [entry for entry in self.device.writes if entry[0] in ("sp", "hy")]
        for _ in range(8):
            self.clock += 1
            self.app.poll_once()
        self.assertTrue(self.app.recording)
        self.assertFalse(self.app.emergency.is_set())
        self.assertEqual([entry for entry in self.device.writes if entry[0] in ("sp", "hy")], original_sp_writes)
        self.app.update_targets(dict(TARGETS, setpoints=[None, None, 50., 50.]))
        self.assertIsNone(self.app.state()["control_warning"])
        self.assertIsNone(self.app.run["hardware_profile"]["authority"]["temperature"])


if __name__ == "__main__":
    unittest.main()
