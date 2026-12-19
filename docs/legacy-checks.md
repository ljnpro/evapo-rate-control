# Open checks from the earlier control suite

These cases reproduced on the earlier source and this maintenance branch. The list counts a parameterized method once. Run the individual test module to inspect its cases.

## test_control

[View test source](../tests/test_control.py)

- `test_actuator_off_floors_preserve_adaptive_on_duration`
- `test_apply_inside_model_regime_uses_current_target_for_correction`
- `test_cold_short_startup_pulse_can_retry_despite_frozen_credit_after_hot_migration`
- `test_heldout_outcomes_cannot_select_another_gain_or_delay`
- `test_high_humidity_approach_has_more_capacity_than_fixed_one_second_mist`
- `test_humidifier_one_second_pilot_and_five_second_off`
- `test_humidity_recovers_after_temperature_blocks_learning`
- `test_local_drying_retains_far_approach_and_observes_near_target`
- `test_mist_approach_uses_pending_dose_budget_and_stays_short`
- `test_mist_second_is_measured_after_controller_output_starts`
- `test_moisture_loss_adapts_instead_of_preserving_approach_bias`
- `test_no_reported_response_uses_bounded_pulses_and_warning`
- `test_off_floor_covers_cold_retry_override_without_spending_false_attempt`
- `test_power_budget_survives_old_wall_expiry_and_counts_existing_doses`
- `test_reacquiring_dry_pilot_cannot_deadlock_normal_pulse_credit`
- `test_slow_response_requires_causal_observation_before_full_control`
- `test_soft_deferral_caps_one_request_and_freezes_only_unpaid_integration`
- `test_unmodeled_feedback_integral_reduces_measured_dry_hold_offset`
- `test_unproductive_load_correction_has_finite_power_across_migration_and_apply`
- `test_variable_temperature_cannot_bypass_historical_dry_budget`

## test_control_handover

[View test source](../tests/test_control_handover.py)

- `test_default_new_start_never_imports_prior_observations`
- `test_opt_in_does_not_start_and_next_explicit_start_seeds_once`
- `test_rejected_handover_is_advisory_and_normal_start_still_works`

## test_control_targets_status_reads

[View test source](../tests/test_control_targets_status_reads.py)

- `test_persistent_status_read_error_keeps_legacy_fallback_non_authoritative`

## test_enable_deferral

[View test source](../tests/test_enable_deferral.py)

- `test_defer_then_retry_with_other_pair_continuing`
- `test_humidity_defer_tracks_fresh_environment_without_control_or_power_credit`

## test_host_candidate

[View test source](../tests/test_host_candidate.py)

- `test_real_dashboard_fake_controller_profile_apply_and_stop_lifecycle`

## test_interlock

[View test source](../tests/test_interlock.py)

- `test_software_reconfigure_resets_changed_pair_and_preserves_other_state`

## test_native_boundary

[View test source](../tests/test_native_boundary.py)

- `test_Stop_or_token_expiry_during_engine_commit_keeps_reservation_but_never_ON`
- `test_commit_reserves_once_before_wire_and_engine_cannot_replay_or_refund`
- `test_enabled_zero_power_waits_without_new_permission_and_Stop_still_OFF`
- `test_full_wetting_upper_floor_and_unknown_history_are_independent`

## test_output_off_floors

[View test source](../tests/test_output_off_floors.py)

- `test_falling_raw_rh_above_goal_can_select_eligible_mist_while_dry_floor_remains`

## test_reviewed_primary

[View test source](../tests/test_reviewed_primary.py)

- `test_healthy_normal_and_eight_priced_policy_not_rewritten_as_generic16`
