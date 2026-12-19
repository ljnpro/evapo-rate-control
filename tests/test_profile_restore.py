"""Off-only cross-version restoration and stop races; no physical controller."""
import threading
import copy
from unittest.mock import patch
import unittest

import test_control_profile as fixtures
TARGETS = fixtures.TARGETS
import server
from server import Dashboard, read_json


class ProfileRestoreTests(unittest.TestCase):
    setUp = fixtures.ProfileSessionTests.setUp
    tearDown = fixtures.ProfileSessionTests.tearDown
    start = fixtures.ProfileSessionTests.start

    def reopen_restore_warning(self):
        reopened = Dashboard(self.primary, recovery_dir=self.backup)
        try:
            reopened.mode = "serial"
            reopened._rehydrate_profile_restore_warning()
            self.assertIsNone(reopened.run)
            return reopened.profile_restore_warning
        finally:
            reopened.close()

    def test_unresolved_restoration_survives_restart_until_later_verified_restore(self):
        self.app.mode = "serial"  # ProfileDevice remains a purely in-memory fixture.
        self.start()
        original = self.device.set_hysteresis
        def fail_restore(channel, value):
            if channel == 2 and value == 2.:
                raise RuntimeError("Injected restoration failure")
            return original(channel, value)
        with patch.object(self.device, "set_hysteresis", side_effect=fail_restore):
            self.app.stop(False)
        before = list(self.device.writes)
        self.assertIn("could not be fully restored", self.reopen_restore_warning())
        self.assertEqual(self.device.writes, before, "Warning recovery must not actuate or restore")
        self.app.override_stop_lock()
        self.start()
        self.assertTrue(self.app.profile_restore_warning, "New Start alone is not restoration evidence")
        self.app.stop(False)
        self.assertIsNone(self.reopen_restore_warning(), "An older partial journal must not outlive a newer verified restoration")

    def test_unfinished_profile_intent_warns_but_wrong_device_and_preview_do_not(self):
        profile = fixtures.plan_profile(self.device.read_snapshot(), TARGETS["setpoints"], "software",
                                        mode="serial", address=1)
        directory = self.primary / "unfinished-intent"
        directory.mkdir()
        metadata = dict(id=directory.name, started_at="2026-10-30T00:00:00+00:00",
                        status="preparing", mode="serial", hardware_profile=profile)
        server.dump_json(directory / "run.json", metadata)
        before = list(self.device.writes)
        self.assertIn("restoration is unconfirmed", self.reopen_restore_warning())
        self.assertEqual(self.device.writes, before)
        reopened = Dashboard(self.primary, recovery_dir=self.backup)
        try:
            reopened._rehydrate_profile_restore_warning()
            self.assertIsNone(reopened.profile_restore_warning, "Preview must not inherit a real-device warning")
            reopened.mode, reopened.address = "serial", 2
            reopened._rehydrate_profile_restore_warning()
            self.assertIsNone(reopened.profile_restore_warning, "Another address must not inherit this lineage")
        finally:
            reopened.close()
        metadata["hardware_profile"]["control_engine"] = "legacy"
        server.dump_json(directory / "run.json", metadata)
        self.assertIsNone(self.reopen_restore_warning())

    def test_restored_status_without_full_readback_cannot_clear_warning(self):
        self.app.mode = "serial"
        self.start()
        self.app.stop(False)
        metadata = copy.deepcopy(self.app.run)
        metadata["id"] = "newer-unverified-restoration"
        metadata["started_at"] = "2027-01-01T00:00:00+00:00"
        metadata["profile_restoration"] = dict(status="restored", completed_at="2027-01-01T00:01:00+00:00",
                                               output_disable_confirmed=True)
        directory = self.primary / metadata["id"]
        directory.mkdir()
        server.dump_json(directory / "run.json", metadata)
        self.assertIn("restoration is unconfirmed", self.reopen_restore_warning())

    def test_stop_restores_original_hy_and_accepted_targets_after_all_output_disables(self):
        self.start()
        self.app.poll_once()
        index = len(self.device.writes)
        self.app.stop(False)
        writes = self.device.writes[index:]
        self.assertEqual(writes[:4], [("out", channel, True) for channel in range(1, 5)])
        self.assertFalse(any(kind == "out" and not value for kind, _, value in writes))
        self.assertEqual(self.device.hy, [3., 2., 1., 1.])
        self.assertEqual(self.device.sp, [70., 70., 50., 50.])
        self.assertEqual(self.app.run["profile_restoration"]["status"], "restored")
        exported = self.app.export_json(self.app.run["id"])
        final = exported["samples"][-1]
        self.assertEqual(final["sp1"], 69.)
        self.assertEqual(final["sp2"], 71.)
        self.assertEqual(final["hy2"], .1)
        self.assertEqual(final["control_algorithm"], self.app.run["control_algorithm"])
        self.assertEqual(final["temperature_feedback_basis"], "pair_mean")
        self.assertTrue(all(final[f"disabled{i}"] for i in range(1, 5)))
        self.assertFalse(any(final[f"commanded_on{i}"] or final[f"reported_on{i}"] for i in range(1, 5)))

    def test_removed_pair_restores_last_accepted_target_and_never_selected_sp_is_untouched(self):
        self.start(setpoints=[70., 70., None, None])
        self.app.update_targets(dict(TARGETS, setpoints=[71., 71., None, None]))
        self.app.update_targets(dict(TARGETS, setpoints=[None] * 4))
        self.app.stop(False)
        self.assertEqual(self.device.sp, [71., 71., 40., 20.])
        self.assertEqual(self.device.hy, [3., 2., 1., 1.])
        self.assertEqual(self.app.run["target_history"][-1]["setpoints"], [None] * 4)

    def test_failed_first_hy_and_stop_after_arm_restore_pre_run_sp_not_requested_targets(self):
        before = list(self.device.sp)
        self.device.fail_hy = 1
        with self.assertRaises(RuntimeError):
            self.start()
        self.assertEqual(self.device.sp, before)
        self.assertEqual(self.device.hy, [3., 2., 1., 1.])
        self.assertFalse(any(kind == "sp" for kind, _, _ in self.device.writes))
        self.device.fail_hy = None
        self.app.override_stop_lock()
        real_arm = self.app.supervisor.arm
        def cancel_after_arm(*args, **kwargs):
            snapshot = real_arm(*args, **kwargs)
            self.app.latch_stop(True)
            return snapshot
        with patch.object(self.app.supervisor, "arm", side_effect=cancel_after_arm):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.start()
        self.assertEqual(self.device.sp, before)
        self.assertEqual(self.device.hy, [3., 2., 1., 1.])
        self.assertTrue(all(self.device.disabled))

    def test_hy_or_sp_restore_failure_warns_without_revoking_confirmed_off_then_retry_succeeds(self):
        self.start()
        original_hy = self.device.set_hysteresis
        def fail_original_hy(channel, value):
            if channel == 2 and value == 2.:
                raise RuntimeError("HY restore ACK missing")
            return original_hy(channel, value)
        with patch.object(self.device, "set_hysteresis", side_effect=fail_original_hy):
            result = self.app.stop(False)
        self.assertTrue(result["safety"]["stop_confirmed"])
        self.assertTrue(all(self.device.disabled))
        self.assertIn("could not be fully restored", result["profile_restore_warning"])
        self.assertEqual(self.app.run["profile_restoration"]["status"], "partial")
        self.app.stop(False)
        self.assertIsNone(self.app.state()["profile_restore_warning"])
        self.assertEqual(read_json(self.app.run_path(self.app.run["id"]) / "run.json")["profile_restoration"]["status"], "restored")
        self.app.override_stop_lock()
        self.start()
        original_sp = self.device.set_setpoint
        def fail_logical_sp(channel, value):
            if channel == 2 and value == 70.:
                raise RuntimeError("SP restore ACK missing")
            return original_sp(channel, value)
        with patch.object(self.device, "set_setpoint", side_effect=fail_logical_sp):
            result = self.app.stop(False)
        self.assertTrue(result["safety"]["stop_confirmed"])
        self.assertTrue(result["profile_restore_warning"])
        self.assertEqual(self.device.hy, [3., 2., 1., 1.])
        self.assertEqual(self.device.sp[1], 71.)

    def test_unconfirmed_output_shutdown_never_attempts_parameter_restore(self):
        self.start()
        self.app.poll_once()
        self.assertFalse(self.device.disabled[1])
        original_out = self.device.set_output_disabled
        def fail_disable(channel, disabled):
            if channel == 2 and disabled:
                raise RuntimeError("Disable failed")
            return original_out(channel, disabled)
        before = len(self.device.writes)
        with patch.object(self.device, "set_output_disabled", side_effect=fail_disable):
            result = self.app.stop(False)
        self.assertFalse(result["safety"]["stop_confirmed"])
        self.assertFalse(any(kind in ("sp", "hy") for kind, _, _ in self.device.writes[before:]))
        self.assertEqual(self.app.run["profile_restoration"]["status"], "skipped")

    def test_idle_recovery_repairs_previous_partial_restore_after_fresh_all_off(self):
        self.app.mode = "serial"
        self.start()
        original = self.device.set_hysteresis
        def fail_once(channel,value):
            if channel == 2 and value == 2.:
                raise RuntimeError("Disconnected during previous restoration")
            return original(channel,value)
        with patch.object(self.device,"set_hysteresis",side_effect=fail_once):
            self.app.stop(False)
        self.assertTrue(self.app.profile_restore_warning)
        before = len(self.device.writes)
        self.app._recover_profile_after_safe_off()
        self.assertIsNone(self.app.profile_restore_warning)
        self.assertEqual(self.device.hy,[3.,2.,1.,1.])
        self.assertEqual(self.device.sp,[70.,70.,50.,50.])
        self.assertFalse(any(kind=="out" for kind,ch,val in self.device.writes[before:]))
        self.assertIsNone(self.reopen_restore_warning())

    def test_pending_restoration_never_runs_inside_experiment_or_without_off_proof(self):
        self.app.mode = "serial"
        self.start()
        self.app.profile_restore_warning = "Previous recovery pending"
        before = list(self.device.writes)
        self.app._recover_profile_after_safe_off()
        self.assertEqual(self.device.writes,before)
        self.app.recording = False
        self.app.control_owned = False
        self.app.stop_confirmed = False
        self.app._recover_profile_after_safe_off()
        self.assertEqual(self.device.writes,before)

    def test_restore_read_timeout_reconciles_after_applied_hy_without_replaying_write(self):
        self.start()
        original_hy = self.device.set_hysteresis
        failed = False
        def applied_then_timeout(channel, value):
            nonlocal failed
            result = original_hy(channel, value)
            if channel == 1 and value == 3. and not failed:
                failed = True
                raise server.SerialResponseTimeout("FC03 FE restore read timeout")
            return result
        before = len(self.device.writes)
        with patch.object(self.device, "set_hysteresis", side_effect=applied_then_timeout):
            state = self.app.stop(False)
        writes = self.device.writes[before:]
        self.assertTrue(state["safety"]["stop_confirmed"])
        self.assertIsNone(state["profile_restore_warning"])
        self.assertEqual(self.device.hy, [3., 2., 1., 1.])
        self.assertEqual(self.device.sp, [70., 70., 50., 50.])
        self.assertEqual(writes.count(("hy", 1, 3.)), 1)
        self.assertFalse(any(kind == "out" and not value for kind, _, value in writes))
        self.assertEqual(len(self.app.run["profile_restoration"]["retries"]), 1)

    def test_restore_persistent_timeout_is_bounded_and_retains_truthful_warning(self):
        self.start()
        original_hy = self.device.set_hysteresis
        attempts = []
        def missing_restore(channel, value):
            if channel == 1 and value == 3.:
                attempts.append(channel)
                raise server.SerialResponseTimeout("Persistent restore timeout")
            return original_hy(channel, value)
        with patch.object(self.device, "set_hysteresis", side_effect=missing_restore):
            state = self.app.stop(False)
        self.assertEqual(len(attempts), 2)
        self.assertTrue(state["safety"]["stop_confirmed"])
        self.assertTrue(state["profile_restore_warning"])
        self.assertEqual(self.device.hy[2:], [1., 1.])

    def test_restore_retry_never_overwrites_external_change_after_timeout(self):
        self.start()
        original_hy = self.device.set_hysteresis
        def interrupted_restore(channel, value):
            if channel == 1 and value == 3.:
                self.device.hy[1] = .7
                raise server.SerialResponseTimeout("Interrupted while another setting changed")
            return original_hy(channel, value)
        before = len(self.device.writes)
        with patch.object(self.device, "set_hysteresis", side_effect=interrupted_restore):
            state = self.app.stop(False)
        self.assertEqual(self.device.hy[1], .7)
        self.assertTrue(state["profile_restore_warning"])
        self.assertFalse(any(kind == "sp" and channel in (1, 2)
                             for kind, channel, value in self.device.writes[before:]))

    def test_unknown_external_parameters_are_not_overwritten_during_restore(self):
        self.start()
        self.device.hy[1] = .7
        before = len(self.device.writes)
        result = self.app.stop(False)
        self.assertTrue(result["safety"]["stop_confirmed"])
        self.assertEqual(self.device.hy[1], .7)
        self.assertTrue(result["profile_restore_warning"])
        self.assertFalse(any(kind in ("sp", "hy") and channel in (1, 2)
                             for kind, channel, _ in self.device.writes[before:]))

    def test_restoration_survives_failed_result_persistence_without_fabricating_new_baseline(self):
        self.start()
        original_dump = server.dump_json
        def blocked_result(path, metadata):
            if metadata.get("profile_restoration"):
                raise PermissionError("Restoration result cannot be saved")
            return original_dump(path, metadata)
        with patch("server.dump_json", side_effect=blocked_result):
            result = self.app.stop(False)
        self.assertTrue(result["safety"]["stop_confirmed"])
        self.assertEqual(self.device.hy, [3., 2., 1., 1.])
        self.assertEqual(self.device.sp, [70., 70., 50., 50.])
        self.assertTrue(self.app._metadata_dirty)
        # Simulate losing only in-memory restoration status. The policy saved
        # before Start already permits exactly these original HY values.
        previous = self.app._profile_history()
        self.assertTrue(previous["restore_on_stop"])
        self.assertNotIn("restoration", previous)
        self.app._retry_storage_locked()
        self.app.override_stop_lock()
        self.start(control_engine="classic")
        self.assertEqual(self.app.run["hardware_profile"]["original_hysteresis"], [3., 2., 1., 1.])

    def test_stop_during_apply_restores_last_accepted_targets_without_enabling(self):
        self.start()
        self.app.poll_once()
        entered, release = threading.Event(), threading.Event()
        original_sp = self.device.set_setpoint
        errors = []
        def pause_first_changed_sp(channel, value):
            original_sp(channel, value)
            if channel == 1 and value == 70. and not entered.is_set():
                entered.set()
                self.assertTrue(release.wait(3))
        def edit():
            try:
                self.app.update_targets(dict(TARGETS, setpoints=[71., 71., 50., 50.]))
            except RuntimeError as exc:
                errors.append(str(exc))
        before = len(self.device.writes)
        with patch.object(self.device, "set_setpoint", side_effect=pause_first_changed_sp):
            worker = threading.Thread(target=edit)
            worker.start()
            self.assertTrue(entered.wait(3))
            self.app.latch_stop(True)
            stopper = threading.Thread(target=self.app.stop)
            stopper.start()
            release.set()
            worker.join(4)
            stopper.join(4)
            self.assertFalse(worker.is_alive() or stopper.is_alive())
        self.assertTrue(errors and "interrupted" in errors[0])
        self.assertEqual(self.app.run["target_revision"], 0)
        self.assertEqual(self.device.sp, [70., 70., 50., 50.])
        self.assertEqual(self.app.run["hardware_profile"]["restore_setpoints"], self.device.sp)
        self.assertEqual(self.app.run.get("requested_setpoints", self.app.run["setpoints"]), self.device.sp)
        saved = read_json(self.app.run_path(self.app.run["id"]) / "run.json")
        self.assertTrue(server.restoration_is_verified(self.app._metadata_profile(saved)))
        self.assertEqual(saved["target_update_pending"]["requested_setpoints"][:2], [71., 71.])
        saved["profile_restoration"]["readback"][0]["sp"] = 71.
        self.assertFalse(server.restoration_is_verified(self.app._metadata_profile(saved)))
        self.assertEqual(self.device.hy, [3., 2., 1., 1.])
        self.assertTrue(all(self.device.disabled))
        writes = self.device.writes[before:]
        self.assertNotIn(("sp", 2, 72.), writes)
        self.assertFalse(any(kind == "out" and not value for kind, _, value in writes))

    def test_filesystem_finalization_does_not_hold_hardware_gate_and_start_is_blocked(self):
        self.start()
        original_dump = server.dump_json
        checked = []
        def verify_gate(path, metadata):
            if metadata.get("profile_restoration") and not checked:
                acquired = threading.Event()
                def try_hardware_gate():
                    with self.app.write_gate:
                        acquired.set()
                worker = threading.Thread(target=try_hardware_gate)
                worker.start()
                self.assertTrue(acquired.wait(1), "Filesystem work held the hardware gate")
                worker.join(1)
                with self.assertRaisesRegex(ValueError, "in progress"):
                    self.start()
                checked.append(True)
            return original_dump(path, metadata)
        with patch("server.dump_json", side_effect=verify_gate):
            self.app.stop(False)
        self.assertEqual(checked, [True])


if __name__ == "__main__":
    unittest.main()
