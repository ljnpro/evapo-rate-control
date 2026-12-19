"""Pure software control tests; synthetic plants do not certify hardware tuning."""
from pathlib import Path
import math
import copy
import random
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from control import SoftwarePairController, ActuatorResponseModel


class SoftwareControlTests(unittest.TestCase):
    def test_release_default_has_no_operator_recovery_authorization(self):
        module=sys.modules[SoftwarePairController.__module__]
        self.assertIsNone(module.LEGACY_DRY_CONTEXT_RECOVERY)

    def test_matching_historical_signature_without_authorization_stays_exhausted(self):
        module=sys.modules[SoftwarePairController.__module__]
        self.assertIsNone(module.LEGACY_DRY_CONTEXT_RECOVERY)
        c,now=self._authorized_expired_legacy_context(authorize=False)
        original=dict(c.dry_load_follow)
        decision=c.step(now=now+1.,pv=15.8,target=10.)
        self.assertEqual(decision["requested_direction"],0)
        self.assertNotIn("legacy_recovery_deadline",c.dry_load_follow)
        self.assertEqual(c.dry_load_follow["opened_at"],original["opened_at"])
        self.assertEqual(c.dry_load_follow["powered_s"],original["powered_s"])
        self.assertEqual(c.dry_load_follow["total_powered_s"],original["total_powered_s"])
        self.assertGreaterEqual(c.dry_load_follow["context_acquisition"]["attempts_without_progress"],6)
        self.assertIsNone(module.LEGACY_DRY_CONTEXT_RECOVERY)

    def _authorized_expired_legacy_context(self, *, authorize=True):
        from unittest.mock import patch
        module=sys.modules[SoftwarePairController.__module__]
        auth=dict(id="explicit-test-only-legacy-authorization",
            grant_min=120981.060021,grant_max=120987.060021,powered_s=17.718,
            total_powered_s=720.784,prior_attempts=5,attempt_limit=8)
        if authorize:
            patcher=patch.object(module,"LEGACY_DRY_CONTEXT_RECOVERY",auth)
            patcher.start();self.addCleanup(patcher.stop)
        c=SoftwareControlTests._exhausted_cold_budget_after_successful_60c_hold()
        grant=(auth["grant_min"]+auth["grant_max"])/2.
        now=grant+1000.
        c.last_time=now;c.last_pv=15.8;c.last_transition=grant+755.906;c.direction=0
        c.last_power_time=grant+755.906
        m=c.response_model;m.latest_pv=15.8
        m.history=[];cursor=grant+100.
        # Three actual pulses; root independently proved two additional zero-HOUT
        # enables in the now-pruned legacy history. Authorization retains FIVE.
        for start in (grant+370.,grant+558.,grant+750.):
            m.history.extend([(cursor,start,0,0.,0),(start,start+5.906,-1,1.,0)]);cursor=start+5.906
        m.history.append((cursor,now,0,0.,0));m.last_observation=(now,0,0.,0)
        m.motion_samples=[(now-180.+i,15.8) for i in range(181)]
        m.environment_samples=[(now-900.+i,40.) for i in range(902)]
        m.dry_feedback_evidence.update(observed_at=grant-100.,response_at=grant-200.)
        c.dry_load_follow.update(opened_at=grant,context_reacquired_at=grant,context_reacquiring=True,
            temperature=40.,powered_s=auth["powered_s"],total_powered_s=auth["total_powered_s"],accounted_at=now)
        c.dry_unknown_retry.update(powered_s=107.718,accounted_at=now)
        return c,now

    def test_reviewed_legacy_recovery_preserves_exact_costs_deadlines_and_attempts(self):
        from control_update import migrate_controller
        c,now=self._authorized_expired_legacy_context()
        original=c.dry_load_follow["opened_at"];cost=c.dry_load_follow["total_powered_s"]
        c=migrate_controller(c,sys.modules[SoftwarePairController.__module__])
        d=c.step(now=now+1.,pv=15.8,target=10.)
        state=c.dry_load_follow
        self.assertEqual(d["requested_direction"],-1)
        self.assertEqual(state["opened_at"],original)
        self.assertEqual(state["legacy_original_deadline"],original+900.)
        self.assertEqual(state["legacy_recovery_started_at"],now+1.)
        self.assertEqual(state["legacy_recovery_deadline"],now+901.)
        self.assertEqual(state["powered_s"],17.718)
        self.assertEqual(state["total_powered_s"],cost)
        self.assertEqual(state["context_acquisition"]["attempts_without_progress"],5)
        self.assertEqual(state["context_acquisition"]["attempt_limit"],8)
        deadline=state["legacy_recovery_deadline"]
        for tick in (now+2.,now+3.):
            c.reset(preserve_response=True)
            c=migrate_controller(c,sys.modules[SoftwarePairController.__module__])
            c.response_model.observe_environment(tick,40.)
            c.step(now=tick,pv=15.8,target=10.)
            self.assertEqual(c.dry_load_follow["legacy_recovery_deadline"],deadline)
            self.assertEqual(c.dry_load_follow["total_powered_s"],cost)

    def test_unmatched_expired_context_never_gets_legacy_recovery(self):
        for change in ("grant","cost"):
            c,now=self._authorized_expired_legacy_context()
            if change=="grant":c.dry_load_follow["context_reacquired_at"]-=20.
            else:c.dry_load_follow["total_powered_s"]+=1.
            d=c.step(now=now+1.,pv=15.8,target=10.)
            self.assertEqual(d["requested_direction"],0)
            self.assertNotIn("legacy_recovery_deadline",c.dry_load_follow)

    def test_new_grant_after_older_policy_downgrade_cannot_reuse_legacy_window(self):
        c,now=self._authorized_expired_legacy_context()
        c.step(now=now+1.,pv=15.8,target=10.)
        original=c.dry_load_follow["legacy_original_deadline"]
        recovery=c.dry_load_follow["legacy_recovery_deadline"]
        # Older policy grants a genuinely new context with dict.update, retaining
        # fields it does not understand. New policy must bind its ledger anew.
        grant=now+1000.
        c.dry_load_follow.update(opened_at=grant,context_reacquired_at=grant,
                                powered_s=0.,context_reacquiring=True)
        c.response_model.history=[(grant,grant+1.,0,0.,0)]
        c._prepare_context_acquisition(grant+1.,c.dry_load_follow)
        a=c.dry_load_follow["context_acquisition"]
        self.assertEqual(a["started_at"],grant)
        self.assertEqual(a["attempt_limit"],6)
        self.assertEqual(c.dry_load_follow["legacy_original_deadline"],original)
        self.assertEqual(c.dry_load_follow["legacy_recovery_deadline"],recovery)
        self.assertTrue(c._dry_load_exhausted(grant+901.,c.dry_load_follow))

    def test_exhausted_cold_budget_still_stops_an_untracked_active_run(self):
        c=self._cold_stalled_dryer()
        c.dry_unknown_retry=dict(started_at=0.,powered_s=90.,accounted_at=215.,
            last_retry_at=100.,retrying=False,attempts_without_progress=2)
        requested,reason=c._cold_dry_retry(215.,12.35,10.,-1,100.,-1,-1.,False)
        self.assertEqual(requested,0)
        self.assertEqual(reason,"unknown_dry_budget_exhausted")

    def test_legacy_zero_hout_and_frozen_pv_use_at_most_three_more_attempts(self):
        for output in (0.,100.):
            c,now=self._authorized_expired_legacy_context();active=0;starts=[];powered=0.
            for i in range(1,1102):
                t=now+i
                if i in (250,950):c.reset(preserve_response=True)
                c.response_model.observe_environment(t,40.)
                d=c.step(now=t,pv=15.8,target=10.,active_direction=active,
                    reported_output=output if active else 0.,
                    output_block_reason="not_responding" if active and not output else None)
                if active:powered+=output/100.
                if d["requested_direction"]!=active:
                    active=d["requested_direction"]
                    if active:starts.append(t)
                    c.transition(active,t,reported_output=output if active else 0.)
            self.assertEqual(len(starts),3)
            self.assertEqual(c.dry_load_follow["context_acquisition"]["attempts_without_progress"],8)
            self.assertAlmostEqual(c.dry_load_follow["total_powered_s"],720.784+powered)
            self.assertLessEqual(powered,90.)
            self.assertEqual(active,0)
            self.assertEqual(c.dry_load_follow["legacy_recovery_started_at"],now+1.)

    def test_unknown_context_waits_for_real_output_cycle_without_charging_permission(self):
        c,now=self._authorized_expired_legacy_context()
        c.step(now=now+1.,pv=15.8,target=10.);c.transition(-1,now+1.,reported_output=0.)
        for i in range(2,13):
            t=now+i;c.response_model.observe_environment(t,40.)
            d=c.step(now=t,pv=15.8,target=10.,active_direction=-1,reported_output=0.,output_block_reason="not_responding")
            self.assertEqual(d["requested_direction"],-1)
            self.assertAlmostEqual(c.dry_load_follow["powered_s"],17.718)
        c.response_model.observe_environment(now+13.,40.)
        d=c.step(now=now+13.,pv=15.8,target=10.,active_direction=-1,reported_output=100.)
        self.assertEqual(d["requested_direction"],-1)
        self.assertEqual(c.dry_power_since,now+13.)
        self.assertAlmostEqual(c.dry_load_follow["powered_s"],17.718)
        c.response_model.observe_environment(now+14.,40.)
        d=c.step(now=now+14.,pv=9.9,target=10.,active_direction=-1,reported_output=100.)
        self.assertEqual(d["requested_direction"],0)
        self.assertAlmostEqual(c.dry_load_follow["powered_s"],18.718)

    def test_meaningful_context_dose_reveals_quantized_delayed_and_priming_response(self):
        for priming in (False,True):
            c,now=self._authorized_expired_legacy_context()
            active=0;pv=15.8;response=0.;history=[];on_age=0.;observed=False
            for i in range(1,601):
                t=now+i;on_age=on_age+1. if active else 0.
                history.append(float(active<0 and (not priming or on_age>8.)))
                delayed=history[-13] if len(history)>12 else 0.
                response+=(delayed-response)/10.;pv+=.001-.05*response
                reading=round(pv/.7)*.7
                c.response_model.observe_environment(t,40.)
                d=c.step(now=t,pv=reading,target=10.,active_direction=active,reported_output=100. if active else 0.)
                observed=observed or d["drying_feedback_observed"]
                if d["requested_direction"]!=active:
                    active=d["requested_direction"]
                    c.transition(active,t,reported_output=100. if active else 0.)
            self.assertTrue(observed)
            self.assertLess(pv,15.)
            self.assertGreater(c.dry_load_follow["total_powered_s"],720.784)
            self.assertEqual(c.dry_load_follow["legacy_original_deadline"],c.dry_load_follow["opened_at"]+900.
                if c.dry_load_follow["opened_at"]==c.dry_load_follow["legacy_original_opened_at"]
                else c.dry_load_follow["legacy_original_opened_at"]+900.)

    @staticmethod
    def _exhausted_cold_budget_after_successful_60c_hold(temperature=40.):
        # Real-shaped retained state: the original cold acquisition exhausted,
        # subsequently proved drying at60C, then H was omitted during cooling.
        # Counters retain costs after detailed old intervals age out of history.
        c=SoftwarePairController("humidity")
        c.target=10.;c.last_time=11000.;c.last_pv=15.25
        c.last_transition=8000.;c.last_power_direction=c.prior_direction=-1
        c.last_power_time=8000.;c.integral=-.3;c.credit=2.5
        m=c.response_model;m.set_regime(10.)
        m.fits[-1]=dict(gain=.14,delay_s=6.,tau_s=2.,drift_per_s=0.,
                       prediction_rejected=True,temperature_context_rejected=True)
        m.history=[(10100.,11000.,0,0.,m.generation)]
        m.last_observation=(11000.,0,0.,m.generation)
        m.motion_samples=[(float(t),15.25) for t in range(10820,11001)]
        m.environment_samples=[(float(t),temperature) for t in range(10100,11002)]
        m.dry_feedback_evidence=dict(observed_at=7900.,response_at=7800.,pv=10.,
            temperature=60.,powered_s=20.,minimum_net_decline=.3,span_s=120.,
            source="measured_dry_pulse_contrast",compensated_regulation=True,gain_identified=False)
        c.dry_load_follow=dict(generation=m.generation,target=10.,temperature=60.,
            anchor=None,integral_floor=-.3,opened_at=7900.,refills=4,powered_s=180.,
            total_powered_s=703.066,accounted_at=11000.,maximum_relaxed_target=10.,
            context_reacquired_at=7000.,context_reacquiring=False,qualified_response_at=7800.)
        c.dry_unknown_retry=dict(started_at=0.,powered_s=90.,verified_powered_s=0.,
            accounted_at=11000.,last_retry_at=600.,retrying=False,attempts_without_progress=6)
        return c

    def test_granted_new_thermal_context_is_not_vetoed_by_old_cold_budget(self):
        c=self._exhausted_cold_budget_after_successful_60c_hold()
        d=c.step(now=11001.,pv=15.25,target=10.)
        self.assertEqual(d["requested_direction"],-1)
        self.assertTrue(c.dry_load_follow["context_reacquiring"])
        self.assertEqual(c.dry_load_follow["context_reacquired_at"],11001.)
        self.assertEqual(c.dry_load_follow["powered_s"],0.)
        self.assertEqual(c.dry_load_follow["total_powered_s"],703.066)
        self.assertEqual(c.dry_unknown_retry["powered_s"],90.)
        self.assertEqual(c.dry_unknown_retry["attempts_without_progress"],6)
        self.assertEqual(c.integral,-.3)
        self.assertEqual(c.last_transition,8000.)
        self.assertIsNone(c.response_model.usable_fit(-1))
        self.assertEqual(sum((b-a)*p for a,b,d,p,g in c.response_model.history),0.)

    def test_same_temperature_omit_readd_cannot_refund_exhausted_acquisition(self):
        c=self._exhausted_cold_budget_after_successful_60c_hold(60.)
        grant=c.dry_load_follow["context_reacquired_at"]
        for t in range(11001,11130):
            if t in (11020,11060):c.reset(preserve_response=True)
            c.response_model.observe_environment(float(t),60.)
            d=c.step(now=float(t),pv=15.25,target=10.)
            self.assertEqual(d["requested_direction"],0)
        self.assertEqual(c.dry_load_follow["context_reacquired_at"],grant)
        self.assertEqual(c.dry_unknown_retry["powered_s"],90.)
        self.assertEqual(c.dry_load_follow["total_powered_s"],703.066)

    def test_failed_new_context_stays_finite_across_omit_readd_and_temp_flips(self):
        c=self._exhausted_cold_budget_after_successful_60c_hold()
        active=0;powered=0.;grants=[];starts=[]
        for t in range(11001,12202):
            if t in (11400,12100):c.reset(preserve_response=True)
            c.response_model.observe_environment(float(t),40. if t<12000 else 60.)
            d=c.step(now=float(t),pv=15.25,target=10.,active_direction=active,
                     reported_output=100. if active else 0.)
            if active<0:powered+=1.
            grants.append(c.dry_load_follow.get("context_reacquired_at"))
            if d["requested_direction"]!=active:
                active=d["requested_direction"]
                if active:starts.append(t)
                c.transition(active,float(t),reported_output=100. if active else 0.)
        self.assertGreater(powered,0.)
        self.assertLessEqual(powered,180.)  # Actual ceiling is reachable, never refunded.
        self.assertEqual(set(grants),{11001.})
        self.assertLessEqual(len(starts),6)
        self.assertEqual(active,0)
        self.assertAlmostEqual(c.dry_unknown_retry["powered_s"],90.+powered)
        self.assertAlmostEqual(c.dry_load_follow["total_powered_s"],703.066+powered)
        # Returning to the historical60C context may expose old historical
        # feedback, but cannot make it a fresh response or grant a new budget.
        self.assertEqual(c.response_model.dry_feedback_evidence["response_at"],7800.)
        self.assertIsNone(c.response_model.usable_fit(-1))

    def test_real_new_context_response_exits_reacquisition_without_old_gain_transfer(self):
        c=self._exhausted_cold_budget_after_successful_60c_hold()
        active=0;pv=15.25;response=0.;outputs=[];observed=False;powered=0.
        for t in range(11001,11302):
            outputs.append(float(active<0))
            delayed=outputs[-9] if len(outputs)>8 else 0.
            response+=(delayed-response)/6.
            pv+=.001-.08*response
            c.response_model.observe_environment(float(t),40.)
            d=c.step(now=float(t),pv=pv,target=10.,active_direction=active,
                     reported_output=100. if active else 0.)
            if active<0:powered+=1.
            observed=observed or d["drying_feedback_observed"]
            if d["requested_direction"]!=active:
                active=d["requested_direction"]
                c.transition(active,float(t),reported_output=100. if active else 0.)
        self.assertTrue(observed)
        self.assertFalse(c.dry_load_follow["context_reacquiring"])
        self.assertGreater(c.response_model.dry_feedback_evidence["response_at"],11001.)
        self.assertLess(pv,15.)
        self.assertGreater(powered,5.)
        self.assertAlmostEqual(c.dry_load_follow["total_powered_s"],703.066+powered)
        self.assertGreaterEqual(c.dry_unknown_retry["powered_s"],90.)
        fit=c.response_model.usable_fit(-1)
        if fit is not None:
            self.assertGreater(fit["fitted_at"],11001.)
            self.assertGreater(fit["training_end"],11001.)
            self.assertEqual(fit["temperature_reference"],40.)
            self.assertTrue(any(item["fit"].get("prediction_rejected")
                                for item in c.response_model.fit_archive))
        else:
            self.assertTrue(c.response_model.fits[-1]["prediction_rejected"])

    def test_opposite_unpaid_credit_cannot_become_a_heat_burst_on_hot_migration(self):
        from control_update import migrate_controller
        c=SoftwarePairController("temperature")
        c.target=60.;c.heat_policy_revision=1;c.prior_direction=1
        c.last_time=0.;c.last_pv=59.9;c.last_transition=-40.
        c.integral=-.2;c.credit=10.;c.diagnostics={"demand":-.3}
        del c.credit_direction  # Actual pre-R26 object schema.
        c.response_model.history=[(-50.,-45.,1,1.,0),(-45.,0.,0,0.,0)]
        history=list(c.response_model.history)
        c=migrate_controller(c,sys.modules[SoftwarePairController.__module__])
        d=c.step(now=1.,pv=59.9,target=60.)
        self.assertEqual(d["requested_direction"],0)
        self.assertLessEqual(c.credit,.2)
        self.assertEqual(c.integral,-.2)
        self.assertEqual(c.response_model.history[:2],history)

    def test_heat_pi_off_is_not_overridden_by_maintenance_or_five_second_on_hold(self):
        for elapsed in (.5,1.,2.):
            c=SoftwarePairController("temperature")
            c.step(now=0.,pv=60.,target=60.)
            c.integral=-.4;c.credit=0.
            c.response_model.fits[1]=dict(gain=.1,delay_s=8.,tau_s=10.,drift_per_s=-.01)
            c.transition(1,0.,reported_output=100.)
            d=c.step(now=elapsed,pv=60.,target=60.,active_direction=1,reported_output=100.)
            self.assertEqual(d["requested_direction"],0)
            self.assertEqual(d["min_dwell_s"],0.)

    def test_soft_off_preference_requires_validated_headroom_and_never_creates_on(self):
        for kind,direction,target in (("temperature",1,40.),("humidity",1,55.),("humidity",-1,20.)):
            c=SoftwarePairController(kind)
            c.step(now=30.,pv=target,target=target)
            c.response_model.motion_samples=[(float(t),target) for t in range(31)]
            fit=dict(gain=.1,delay_s=8.,tau_s=10.,drift_per_s=0.,rmse=.01,
                     validation_rmse=.01,prediction_validated=True)
            c.response_model.fits[direction]=fit
            preferred=c._preferred_off_s(30.,target,target,direction,5.)
            self.assertEqual(preferred,5.+c.minimum_off_s(direction))
            # Stable eligibility can extend far beyond20/60s without a timer
            # eventually forcing ON; every fresh sample rechecks headroom.
            self.assertGreater(c._preferred_off_s(30.,target,target,direction,600.),600.)
            fit["prediction_validated"]=False
            self.assertEqual(c._preferred_off_s(30.,target,target,direction,5.),c.minimum_off_s(direction))
            fit["prediction_validated"]=True;fit["prediction_error_bound"]=.5
            self.assertEqual(c._preferred_off_s(30.,target,target,direction,5.),c.minimum_off_s(direction))
        c=SoftwarePairController("temperature")
        c.step(now=0.,pv=40.,target=40.);c.integral=-.12
        c.last_transition=-100.
        for now in range(1,60):
            self.assertEqual(c.step(now=float(now),pv=40.,target=40.)["requested_direction"],0)

    def test_soft_deferral_caps_one_request_and_freezes_only_unpaid_integration(self):
        c=SoftwarePairController("temperature")
        c.step(now=30.,pv=39.9,target=40.)
        c.response_seen=True;c.integral=0.;c.credit=10.;c.last_transition=25.
        c.response_model.motion_samples=[(float(t),39.9) for t in range(31)]
        c.response_model.fits[1]=dict(gain=.1,delay_s=8.,tau_s=10.,drift_per_s=0.,rmse=.01,
                                    validation_rmse=.01,prediction_validated=True)
        d=c.step(now=31.,pv=39.9,target=40.)
        self.assertEqual(d["decision"],"tracking_headroom_wait")
        self.assertEqual(c.integral,0.)
        self.assertLessEqual(c.credit,c.tuning.pulse_credit_s)
        c.response_model.fits[1]["prediction_rejected"]=True
        d=c.step(now=32.,pv=39.6,target=40.)
        self.assertEqual(d["requested_direction"],1)
        self.assertEqual(d["preferred_off_s"],5.)

    def test_bulk_heat_does_not_cycle_or_pause_for_passive_observer(self):
        c=SoftwarePairController("temperature")
        c.step(now=0.,pv=30.,target=60.);c.transition(1,0.,reported_output=100.)
        for now in range(1,90):
            d=c.step(now=float(now),pv=30.+now*.01,target=60.,active_direction=1,reported_output=100.)
            self.assertEqual(d["requested_direction"],1)
        self.assertGreater(sum((b-a)*p for a,b,d,p,g in c.response_model.history if d>0),80.)

    def test_directional_credit_keeps_earned_heat_debit_across_transient_cooling(self):
        c=SoftwarePairController("temperature")
        c.target=40.;c.heat_policy_revision=1;c.prior_direction=1
        c.last_time=0.;c.last_pv=40.;c.last_transition=-30.
        c.credit_direction=1;c.credit=-3.;c.integral=-.3
        c.step(now=1.,pv=40.,target=40.)
        self.assertEqual(c.credit_direction,-1)
        self.assertEqual(c.direction_credits[1],-3.)
        c.integral=0.
        d=c.step(now=2.,pv=39.9,target=40.)
        self.assertEqual(c.credit_direction,1)
        self.assertLess(c.credit,-2.)
        self.assertEqual(d["requested_direction"],0)

    def test_actuator_off_floors_preserve_adaptive_on_duration(self):
        for kind,target,pv,direction in (("temperature",60.,59.5,1),
                                         ("humidity",50.,55.,-1),("humidity",50.,45.,1)):
            with self.subTest(kind=kind,direction=direction):
                c=SoftwarePairController(kind)
                c.step(now=0.,pv=pv,target=target)
                c.response_model.unknown_directions.clear()
                c.transition(0,0.,reported_output=0.)
                c.credit=10.
                floor=10. if direction<0 else 5.
                d=c.step(now=floor-.01,pv=pv,target=target)
                self.assertEqual(d["requested_direction"],0)
                self.assertGreaterEqual(d["min_off_s"],floor)
                d=c.step(now=floor,pv=pv,target=target)
                self.assertEqual(d["requested_direction"],direction)
                self.assertLess(c.minimum_on_s(direction),10.)

    def test_off_floor_hot_migration_reuses_elapsed_clock_without_new_start_buffer(self):
        from control_update import migrate_controller
        for off_at,expected in ((-20.,1),(-3.,0)):
            with self.subTest(off_at=off_at):
                c=SoftwarePairController("temperature")
                c.target=60.;c.heat_policy_revision=1;c.prior_direction=1
                c.last_time=-1.;c.last_pv=59.5;c.last_transition=off_at;c.credit=10.
                c.response_model.history=[(off_at,-1.,0,0.,0)]
                c.response_model.last_observation=(-1.,0,0.,0)
                c=migrate_controller(c,sys.modules[SoftwarePairController.__module__])
                d=c.step(now=0.,pv=59.5,target=60.)
                self.assertEqual(d["requested_direction"],expected)
                self.assertEqual(c.last_transition,off_at)
                if not expected:self.assertEqual(c.step(now=2.,pv=59.5,target=60.)["requested_direction"],1)

    def test_apply_reset_and_feedback_change_do_not_refund_confirmed_off_age(self):
        c=SoftwarePairController("temperature")
        c.step(now=0.,pv=29.,target=30.)
        c.transition(0,0.,reported_output=0.)
        c.reset(preserve_response=True)
        c.change_feedback_sensor()
        c.observe_idle(3.,29.)
        c.credit=10.
        self.assertEqual(c.step(now=4.99,pv=29.,target=31.)["requested_direction"],0)
        c.credit=10.
        self.assertEqual(c.step(now=5.,pv=29.,target=31.)["requested_direction"],1)

    def test_off_floor_covers_cold_retry_override_without_spending_false_attempt(self):
        c=self._cold_stalled_dryer();c.last_transition=206.
        c.response_model.observe_environment(215.,60.)
        d=c.step(now=215.,pv=12.35,target=10.)
        self.assertEqual(d["requested_direction"],0)
        self.assertIsNone(c.dry_unknown_retry["last_retry_at"])
        c.response_model.observe_environment(216.,60.)
        self.assertEqual(c.step(now=216.,pv=12.35,target=10.)["requested_direction"],-1)

    def test_short_mist_and_immediate_safety_off_are_not_ten_second_on(self):
        c=SoftwarePairController("humidity")
        c.step(now=0.,pv=60.,target=70.)
        c.transition(1,0.,reported_output=100.)
        d=c.step(now=1.,pv=60.,target=70.,active_direction=1,reported_output=100.)
        self.assertEqual(d["requested_direction"],0)
        self.assertGreaterEqual(d["min_off_s"],5.)
        for kind,target,pv,direction in (("temperature",60.,60.6,1),("humidity",10.,9.9,-1)):
            c=SoftwarePairController(kind)
            c.step(now=0.,pv=target-1. if direction>0 else target+1.,target=target)
            c.transition(direction,0.,reported_output=100.)
            d=c.step(now=.5,pv=pv,target=target,active_direction=direction,reported_output=100.)
            self.assertEqual(d["requested_direction"],0)

    @staticmethod
    def _passive_heat_pilot(active=0,normal=True,unsupported=False):
        return dict(direction=1,start=-120.,start_pv=59.8,phase="pulse" if active else "observe",
            off_time=None if active else -1.,samples=[(0.,59.8)],identifiable=True,
            reported_power_s=24.,power_samples=24,next_fit_at=1000.,unsupported=unsupported,
            allowed_samples=0,total_samples=0,generation=0,target=60.,pulse_start=-3.,
            allowed_history=[],fit_start=-120.,last_disallowed=None,last_allowed=0.,
            fallback=False,clean_retries=0,clean_window=False,normal_output_observation=normal)

    def test_unconfirmed_passive_heat_observer_cannot_change_ordinary_control(self):
        from control_update import migrate_controller
        for active,pv,credit in ((0,59.8,2.),(1,60.0,0.),(0,60.4,0.)):
            with self.subTest(active=active,pv=pv):
                base=SoftwarePairController("temperature")
                base.step(now=0.,pv=pv,target=60.)
                base.last_time=0.;base.last_pv=pv;base.response_seen=True
                base.integral=-.0465652  # Recorded first-R23 hot-state integral.
                base.last_power_direction=base.prior_direction=1;base.last_power_time=0.
                base.last_transition=-3. if active else -10.;base.credit=credit
                m=base.response_model
                m.history=[]
                for t in range(-120,0,10):m.history.extend([(float(t),float(t+2),1,1.,0),(float(t+2),float(t+10),0,0.,0)])
                if active:
                    m.history[-1]=(-8.,-3.,0,0.,0);m.history.append((-3.,0.,1,1.,0))
                    base.mist_power_started_at=-3.
                m.last_observation=(0.,active,float(bool(active)),0)
                observer=copy.deepcopy(base)
                observer.response_model.pilot=self._passive_heat_pilot(active)
                observer=migrate_controller(observer,sys.modules[SoftwarePairController.__module__])
                before=copy.deepcopy(observer.response_model.history)
                decisions=[c.step(now=1.,pv=pv,target=60.,active_direction=active,
                                  reported_output=100. if active else 0.) for c in (base,observer)]
                for key in ("requested_direction","demand","min_on_s","min_off_s","min_dwell_s",
                            "on_dwell_s","off_dwell_s","integral","pulse_credit_s","learning","coast_remaining_s"):
                    self.assertEqual(decisions[0][key],decisions[1][key],key)
                self.assertEqual(base.integral,observer.integral)
                self.assertEqual(base.credit,observer.credit)
                self.assertEqual(base.response_model.history,observer.response_model.history)
                self.assertEqual(base.response_model.generation,observer.response_model.generation)
                self.assertEqual(observer.response_model.history[0],before[0])

    def test_supported_legacy_below35_heat_pilot_migrates_without_reset_or_blocking(self):
        from control_update import migrate_controller
        for unsupported in (False,True):
            with self.subTest(unsupported=unsupported):
                c=SoftwarePairController("temperature")
                c.target=30.;c.last_time=0.;c.last_pv=29.5;c.prior_direction=1;c.integral=.15
                c.credit=.626169;c.last_transition=-20.
                m=c.response_model;m.set_regime(30.);m.unknown_directions.add(1)
                m.pilot=self._passive_heat_pilot(normal=False,unsupported=unsupported)
                m.history=[(-20.,-15.,1,1.,0),(-15.,0.,0,0.,0)];m.last_observation=(0.,0,0.,0)
                rejected=dict(gain=.2,delay_s=6.,tau_s=6.,drift_per_s=-.01,prediction_rejected=True)
                m.fits[1]=rejected
                c=migrate_controller(c,sys.modules[SoftwarePairController.__module__])
                samples=list(c.response_model.pilot["samples"])
                history=list(c.response_model.history);generation=c.response_model.generation
                c.step(now=1.,pv=29.5,target=30.)
                self.assertNotIn(1,c.response_model.unknown_directions)
                self.assertEqual(c.response_model.pilot["normal_output_observation"],not unsupported)
                self.assertEqual(c.response_model.pilot["unsupported"],unsupported)
                self.assertEqual(c.response_model.pilot["samples"][:len(samples)],samples)
                self.assertEqual(c.response_model.history[0],history[0])
                self.assertEqual(c.response_model.generation,generation)
                self.assertTrue(c.response_model.fits[1]["prediction_rejected"])
                self.assertIsNone(c.response_model.usable_fit(1))
                self.assertGreaterEqual(c.credit,.626169)
                if not unsupported:
                    self.assertGreater(c.credit,.626169)
                    self.assertEqual(c.response_model.gate(1,0,1.),(1,None))

    def test_heat_prior_and_known_direction_are_continuous_across_old_boundaries(self):
        demands={}
        for target in (30.,34.99,35.01,44.99,45.01,50.,60.):
            c=SoftwarePairController("temperature")
            d=c.step(now=0.,pv=target,target=target)
            demands[target]=d["demand"]
            self.assertNotIn(1,c.response_model.unknown_directions)
            self.assertEqual(c.tuning.proportional,.55)
            self.assertEqual(c.tuning.prediction_s,8.)
            c.transition(1,0.,reported_output=100.)
            self.assertIsNone(c.response_model.pilot)
        self.assertLess(abs(demands[34.99]-demands[35.01]),.001)
        self.assertLess(abs(demands[44.99]-demands[45.01]),.001)
        self.assertAlmostEqual(demands[60.],.28)

    def test_r22_heat_prior_migration_preserves_current_demand_and_real_history(self):
        from control_update import migrate_controller
        for target,integral,warm,expected in ((60.,-.38,False,.27),(40.,.05,True,.17)):
            with self.subTest(target=target):
                c=SoftwarePairController("temperature")
                c.target=target;c.last_time=0.;c.last_pv=target;c.prior_direction=1
                c.integral=integral;c.warm_prior_initialized=warm
                c.response_model.history=[(-10.,-9.,1,1.,0)]
                c=migrate_controller(c,sys.modules[SoftwarePairController.__module__])
                d=c.step(now=1.,pv=target,target=target)
                self.assertAlmostEqual(d["demand"],expected)
                self.assertIn((-10.,-9.,1,1.,0),c.response_model.history)
                saved=c.integral
                c.step(now=2.,pv=target,target=target)
                self.assertEqual(c.integral,saved)

    def test_hot_legacy_maintenance_timer_cannot_truncate_warranted_heat(self):
        c=SoftwarePairController("temperature")
        c.step(now=0.,pv=58.,target=60.)
        c.response_model.fits[1]=dict(gain=.08,delay_s=8.,tau_s=12.,drift_per_s=-.02)
        c.integral=-.08
        c.short_heat_maintenance=True;c.heat_maintenance_on_s=1.
        c.transition(1,0.,reported_output=0.)
        for t in range(1,15):
            pv=58. if t<14 else 59.4
            d=c.step(now=float(t),pv=pv,target=60.,active_direction=1,reported_output=100.)
        self.assertEqual(c.mist_power_started_at,1.)
        self.assertEqual(d["requested_direction"],1)
        self.assertEqual(d["decision"],"duty")
        self.assertFalse(c.short_heat_maintenance)
        self.assertGreater(sum((b-a)*p for a,b,d,p,g in c.response_model.history if d>0),12.)

    @staticmethod
    def _predictive_heat_fixture():
        m=ActuatorResponseModel("temperature")
        pulses=[(20.,26.,1,1.,0),(70.,77.,1,1.,0),(130.,137.,1,1.,0),(190.,195.,1,1.,0)]
        m.history=pulses
        samples=[(float(t),40.-.005*t+sum(.1*m._effect(t-a,8.,12.,b-a) for a,b,*_ in pulses)) for t in range(301)]
        pilot=dict(start=0.,samples=samples,reported_power_s=25.,power_samples=25,direction=1,generation=0)
        return m,pilot

    def test_heat_prediction_requires_input_variation_and_unseen_chronological_acceptance(self):
        m,pilot=self._predictive_heat_fixture()
        fit=m._fit(pilot)
        self.assertIsNotNone(fit)
        self.assertEqual(fit["validation_kind"],"chronological_heldout")
        self.assertFalse(fit["gain_identified"])
        selected={key:m.last_fit_candidate[key] for key in ("gain","delay_s","tau_s")}
        pilot["samples"]=[(t,pv+(.8 if t>240 else 0.)) for t,pv in pilot["samples"]]
        self.assertIsNone(m._fit(pilot))
        self.assertEqual({key:m.last_fit_candidate[key] for key in selected},selected)
        m.history=[(0.,300.,1,1.,0)]
        pilot.update(samples=[(float(t),40.+.02*t) for t in range(301)],reported_power_s=300.,power_samples=300)
        self.assertIsNone(m._fit(pilot))

    def test_ordinary_heater_observation_never_blocks_credit_or_requests_excitation(self):
        c=SoftwarePairController("temperature")
        for t in range(13):
            c.step(now=float(t),pv=29.5,target=30.,active_direction=1,reported_output=100.)
        c.transition(0,12.,reported_output=0.)
        self.assertTrue(c.response_model.pilot["normal_output_observation"])
        self.assertEqual(c.response_model.gate(1,0,13.),(1,None))
        c.credit=0.
        d=c.step(now=13.,pv=29.5,target=30.)
        self.assertGreater(c.credit,0.)
        self.assertTrue(d["learning"])

    def test_later_ordinary_heat_pulses_revalidate_prediction_without_erasing_power(self):
        for gain in (.02,.1):
            with self.subTest(gain=gain):
                m=ActuatorResponseModel("temperature")
                fit=dict(gain=.1,delay_s=6.,tau_s=6.,drift_per_s=-.01,fitted_at=-1.)
                m.fits[1]=fit
                for t in range(181):
                    pv=40.-.01*t+sum(gain*m._effect(t-a,6.,6.,5.) for a in range(0,t+1,15))
                    on=t%15<5
                    m.sample(float(t),pv,1 if on else 0,100. if on else 0.,True)
                self.assertEqual(bool(fit.get("prediction_rejected")),gain<.1)
                self.assertTrue(any(d==1 and p>0 for a,b,d,p,g in m.history))

    def test_heating_uncertainty_does_not_bias_center_forecast_or_raw_goal_safety(self):
        m=ActuatorResponseModel("temperature")
        fit=dict(gain=.1,delay_s=6.,tau_s=6.,drift_per_s=-.01,prediction_error_bound=.4)
        m.fits[1]=fit
        self.assertAlmostEqual(m.forecast(0.,40.,1),39.88)
        c=SoftwarePairController("temperature")
        c.step(now=0.,pv=39.,target=40.)
        c.response_model.fits[1]=fit
        c.transition(1,0.,reported_output=100.)
        d=c.step(now=1.,pv=40.6,target=40.,active_direction=1,reported_output=100.)
        self.assertEqual(d["requested_direction"],0)
        self.assertTrue(d["force_stop"])

    @staticmethod
    def _cold_stalled_dryer():
        c=SoftwarePairController("humidity")
        c.target=10.;c.last_time=214.;c.last_pv=12.35
        c.credit=.626169;c.last_transition=11.453;c.last_power_direction=-1;c.prior_direction=-1
        m=c.response_model;m.set_regime(10.)
        m.transition(-1,5.75,12.35);m.transition(0,11.453,12.35)
        m.pilot.update(reported_power_s=3.547,power_samples=4,powered_pulse_count=1)
        m.history=[(7.906,11.453,-1,1.,0),(11.453,214.,0,0.,0)]
        m.last_observation=(214.,0,0.,0)
        m.motion_samples=[(float(t),12.35) for t in range(35,215)]
        for t in range(124,215):m.observe_environment(float(t),60.+.6*math.sin(t*2*math.pi/90.))
        m._fit=lambda pilot:None
        return c

    def test_cold_short_startup_pulse_can_retry_despite_frozen_credit_after_hot_migration(self):
        from control_update import migrate_controller
        c=self._cold_stalled_dryer()
        self.assertFalse(c.response_model.pilot["unsupported"])
        c=migrate_controller(c,sys.modules[SoftwarePairController.__module__])
        c.response_model._fit=lambda pilot:None
        c.response_model.observe_environment(215.,60.+.6*math.sin(215*2*math.pi/90.))
        d=c.step(now=215.,pv=12.35,target=10.)
        self.assertEqual(d["requested_direction"],-1)
        self.assertEqual(d["decision"],"bounded_cold_dry_retry")
        self.assertLess(c.credit,2.5)
        self.assertEqual(c.dry_unknown_retry["started_at"],5.75)
        self.assertAlmostEqual(c.dry_unknown_retry["powered_s"],3.547)
        self.assertEqual(c.integral,0.)

    def test_cold_failed_retry_window_is_finite_across_target_and_temperature_flips(self):
        from control_update import migrate_controller
        c=self._cold_stalled_dryer();active=0;starts=[]
        for t in range(215,1501):
            target=0. if 650<=t<750 else 10.
            temperature=(60. if t<1000 else 40.)+.6*math.sin(t*2*math.pi/90.)
            c.response_model.observe_environment(float(t),temperature)
            d=c.step(now=float(t),pv=12.35,target=target,active_direction=active,
                     reported_output=100. if active else 0.)
            if d["requested_direction"]!=active:
                active=d["requested_direction"]
                if active<0:starts.append(t)
                c.transition(active,float(t),reported_output=100. if active else 0.)
            if t==600:
                c=migrate_controller(c,sys.modules[SoftwarePairController.__module__])
                c.response_model._fit=lambda pilot:None
        self.assertTrue(starts)
        self.assertTrue(all(b-a>=100 for a,b in zip(starts,starts[1:])))
        self.assertLessEqual(c.dry_unknown_retry["powered_s"],91.)
        self.assertEqual(c.dry_unknown_retry["started_at"],5.75)
        self.assertNotIn("verified_powered_s",c.dry_unknown_retry)
        self.assertEqual(active,0)

    def test_cold_retry_healthy_delayed_response_qualifies_without_fitted_gain(self):
        c=self._cold_stalled_dryer();active=0;pv=12.35;response=0.;outputs=[];observed=False
        for t in range(215,916):
            outputs.append(float(active<0))
            delayed=outputs[-13] if len(outputs)>12 else 0.
            response+=(delayed-response)/8.
            pv+=.001-.08*response
            c.response_model.observe_environment(float(t),60.)
            d=c.step(now=float(t),pv=pv,target=10.,active_direction=active,
                     reported_output=100. if active else 0.)
            observed=observed or d["drying_feedback_observed"]
            if d["requested_direction"]!=active:
                active=d["requested_direction"]
                c.transition(active,float(t),reported_output=100. if active else 0.)
        self.assertTrue(observed)
        self.assertLess(pv,11.)
        self.assertGreater(pv,9.5)
        self.assertFalse(c.response_model.fits)

    def test_power_budget_survives_old_wall_expiry_and_counts_existing_doses(self):
        c=self._cold_stalled_dryer()
        c.last_time=1000.;c.response_model.last_observation=(1000.,0,0.,0)
        c.response_model.history=[(7.906,11.453,-1,1.,0),(525.92,531.76,-1,1.,0),(531.76,1000.,0,0.,0)]
        c.response_model.environment_samples=[(float(t),60.) for t in range(850,1002)]
        c.response_model.motion_samples=[(float(t),12.35) for t in range(820,1001)]
        c.dry_unknown_retry=dict(started_at=5.75,powered_s=9.387,accounted_at=1000.,last_retry_at=525.92,retrying=False)
        d=c.step(now=1001.,pv=12.35,target=10.)
        self.assertEqual(d["requested_direction"],-1)
        self.assertAlmostEqual(c.dry_unknown_retry["powered_s"],9.387)
        self.assertEqual(c.dry_unknown_retry["started_at"],5.75)
        self.assertGreater(c.dry_unknown_retry["dose_limit_s"],10.)
        self.assertLessEqual(c.dry_unknown_retry["dose_limit_s"],30.)

    def test_cold_power_permission_is_not_energy_and_raw_goal_stops_before_minimum_dose(self):
        c=self._cold_stalled_dryer()
        c.response_model.observe_environment(215.,60.)
        c.step(now=215.,pv=12.35,target=10.)
        c.transition(-1,215.,reported_output=0.)
        spent=c.dry_unknown_retry["powered_s"]
        for t,output,pv in ((216.,0.,12.35),(217.,100.,12.35),(219.,100.,9.8)):
            c.response_model.observe_environment(t,60.)
            d=c.step(now=t,pv=pv,target=10.,active_direction=-1,reported_output=output)
            if t==216:self.assertEqual(c.dry_unknown_retry["powered_s"],spent)
        self.assertEqual(d["requested_direction"],0)
        self.assertEqual(d["decision"],"dry_target_guard")
        self.assertAlmostEqual(c.dry_unknown_retry["powered_s"]-spent,2.)

    def test_matched_raw_progress_needs_real_power_and_rejects_thermal_only_all_lags(self):
        for lag in (0.,10.,20.,30.,45.,60.):
            for ramp in (False,True):
                with self.subTest(lag=lag,ramp=ramp):
                    c=SoftwarePairController("humidity");m=c.response_model
                    temperature=lambda t:60.+(.002*t if ramp else .85*math.sin(t*2*math.pi/90.))
                    reference=m._log_saturation_pressure(60.)
                    for t in range(-180,1):
                        m.observe_environment(float(t),temperature(t))
                        m.motion_samples.append((float(t),13.*math.exp(reference-m._log_saturation_pressure(temperature(t-lag)))))
                    state=dict(powered_s=9.4)
                    c._observe_cold_dry_progress(0.,state,m.motion_samples[-1][1])
                    state["powered_s"]+=20.;m.history=[(0.,20.,-1,1.,0),(20.,360.,0,0.,0)]
                    for t in range(1,361):
                        m.observe_environment(float(t),temperature(t))
                        pv=13.*math.exp(reference-m._log_saturation_pressure(temperature(t-lag)))
                        m.motion_samples.append((float(t),pv))
                        c._observe_cold_dry_progress(float(t),state,pv)
                    self.assertNotIn("verified_powered_s",state)
                    self.assertIsNone(m.dry_feedback_evidence)

    def test_matched_raw_progress_preserves_total_power_and_grants_no_causal_gain(self):
        for actual_power in (0.,20.):
            with self.subTest(actual_power=actual_power):
                c=SoftwarePairController("humidity");m=c.response_model
                for t in range(-180,1):
                    m.observe_environment(float(t),60.);m.motion_samples.append((float(t),13.))
                state=dict(powered_s=9.4)
                c._observe_cold_dry_progress(0.,state,13.)
                state["powered_s"]+=actual_power
                m.history=[(0.,20.,-1,actual_power/20.,0),(20.,180.,0,0.,0)]
                for t in range(1,181):
                    m.observe_environment(float(t),60.)
                    pv=13. if t<40 else 12.5
                    m.motion_samples.append((float(t),pv))
                    c._observe_cold_dry_progress(float(t),state,pv)
                self.assertEqual(state["powered_s"],9.4+actual_power)
                if actual_power:
                    self.assertEqual(state["verified_powered_s"],state["powered_s"])
                    self.assertFalse(m.dry_feedback_evidence["gain_identified"])
                else:self.assertIsNone(m.dry_feedback_evidence)

    def test_zero_reported_output_has_finite_attempts_without_fake_energy_or_refunds(self):
        c=self._cold_stalled_dryer();active=0;starts=[]
        for t in range(215,1501):
            c.response_model.observe_environment(float(t),60.)
            target=0. if 700<=t<800 else 10.
            d=c.step(now=float(t),pv=12.35,target=target,active_direction=active,reported_output=0.)
            if d["requested_direction"]!=active:
                active=d["requested_direction"]
                if active<0:starts.append(t)
                c.transition(active,float(t),reported_output=0.)
        self.assertLessEqual(len(starts),5)
        self.assertGreater(len(starts),1)
        self.assertAlmostEqual(c.dry_unknown_retry["powered_s"],3.547)
        self.assertNotIn("verified_powered_s",c.dry_unknown_retry)
        self.assertEqual(active,0)
        self.assertIn("finite acquisition paused",d["warning"])

    def test_extended_dry_authority_and_actual_rest_survive_state_migration(self):
        from control_update import migrate_controller
        c=SoftwarePairController("humidity")
        rows=self._dry_seed()
        for row in rows:row["pv"]+=21.
        c.seed_drying_observations(rows)
        c.response_model.observe_environment(0.,40.)
        c.step(now=0.,pv=48.2,target=5.)
        c.transition(-1,0.,reported_output=100.)
        for t in range(1,1201):
            c.response_model.observe_environment(float(t),40.)
            d=c.step(now=float(t),pv=48.2-.01*t,target=5.,active_direction=-1,reported_output=100.)
            if t<1200:self.assertEqual(d["requested_direction"],-1)
            if t==1190:
                old=c
                c=migrate_controller(old,sys.modules[SoftwarePairController.__module__])
                self.assertEqual(c.dry_authority_s,1200.)
                self.assertEqual(c.dry_power_since,0.)
                self.assertEqual(c.response_model.history,old.response_model.history)
                self.assertIsNot(c.response_model.history,old.response_model.history)
        self.assertEqual(d["decision"],"dry_pump_rest")
        self.assertEqual(d["requested_direction"],0)
        c.transition(0,1200.,reported_output=0.)
        for t in range(1201,1231):
            c.response_model.observe_environment(float(t),40.)
            d=c.step(now=float(t),pv=36.2,target=5.)
            if t<1230:self.assertEqual(d["requested_direction"],0)
            if t==1220:
                c=migrate_controller(c,sys.modules[SoftwarePairController.__module__])
                self.assertEqual(c.dry_rest_until,1230.)
        self.assertEqual(d["requested_direction"],-1)
        history=list(c.response_model.history)
        del c.dry_authority_s  # Simulate a source revision predating this field.
        migrated=migrate_controller(c,sys.modules[SoftwarePairController.__module__])
        self.assertEqual(migrated.dry_authority_s,30.)
        self.assertEqual(migrated.response_model.history,history)

    def test_dry_authority_grows_only_with_current_measured_power_and_response(self):
        controls=[]
        for responding in (False,True):
            c=SoftwarePairController("humidity")
            c.seed_drying_observations(self._dry_seed())
            c.response_model._fit=lambda pilot:None
            c.step(now=1.,pv=27.2,target=25.)
            c.transition(-1,1.,reported_output=100.)
            for t in range(2,501):
                pv=27.2-(.003*t if responding else 0.)
                c.response_model.observe_environment(float(t),40.)
                d=c.step(now=float(t),pv=pv,target=25.,active_direction=-1,reported_output=100.)
                if t==200: authority_at_200=c.dry_authority_s
            controls.append(c)
            self.assertIsNone(d["response_gain"])
            if not responding:
                self.assertEqual(c.dry_authority_s,authority_at_200)
                self.assertLess(c.dry_authority_s,300.)
                self.assertFalse(d["feedback_integral_learning"])
        self.assertGreater(controls[1].dry_authority_s,600.)
        self.assertGreater(controls[1].diagnostics["dry_available_duty"],.97)

    def test_dry_authority_gap_resets_privilege_but_preserves_confirmed_dose(self):
        c=SoftwarePairController("humidity")
        c.seed_drying_observations(self._dry_seed())
        c.step(now=1.,pv=27.2,target=25.)
        c.dry_authority_s=600.
        history=list(c.response_model.history)
        c.response_model.observe_environment(20.,40.)
        d=c.step(now=20.,pv=27.2,target=25.)
        self.assertEqual(c.dry_authority_s,30.)
        self.assertEqual(d["decision"],"fresh_sample_reacquire")
        self.assertEqual(c.response_model.history,history)

    def test_extended_low_load_heating_requires_observed_maintenance_context(self):
        for target in (20.,30.,50.,60.):
            c=SoftwarePairController("temperature")
            c.step(now=0.,pv=target-.2,target=target)
            self.assertEqual(c.minimum_on_s(1),1.)
            c.response_model.fits[1]=dict(gain=.13,delay_s=6.,tau_s=7.,drift_per_s=-.005)
            c.response_model.pilot=None
            prior=(.55+(target-40.)*.005) if target>=35. else 0.
            c.integral=.05-prior
            d=c.step(now=1.,pv=target-.1,target=target)
            self.assertEqual(d["min_on_s"],1.)
            self.assertEqual(d["min_off_s"],5.)
        c=SoftwarePairController("temperature")
        c.step(now=0.,pv=59.8,target=60.)
        c.integral=.3
        c.response_model.fits[1]=dict(gain=.13,delay_s=6.,tau_s=7.,drift_per_s=-.09)
        self.assertEqual(c.step(now=1.,pv=59.8,target=60.)["min_on_s"],1.)

    def test_humidity_fit_is_local_to_actual_temperature_not_only_target(self):
        for reference,next_temperature in ((20.,40.),(40.,60.),(30.,40.)):
            model=ActuatorResponseModel("humidity")
            model.set_regime(50.)
            model.observe_environment(0.,reference)
            fit=dict(gain=.2,delay_s=10.,tau_s=15.,drift_per_s=-.01,
                     temperature_reference=reference,temperature_range=[reference-.2,reference+.2])
            model.fits[1]=fit
            model.history=[(-1.,0.,1,1.,0)]
            model.models[(0,1)]=fit
            self.assertIs(model.usable_fit(1),fit)
            model.observe_environment(1.,next_temperature)
            self.assertIsNone(model.usable_fit(1))
            self.assertTrue(fit["temperature_context_rejected"])
            self.assertEqual(model.command_target,50.)
            self.assertEqual(model.history,[(-1.,0.,1,1.,0)])
            self.assertGreater(model.pending_effect(1.),0.)
            self.assertEqual(model.pending_effect(1.,for_prediction=True),0.)
            self.assertTrue(model.mist_response_pending(1.))
            model.observe_environment(2.,reference)
            self.assertIsNone(model.usable_fit(1))  # No silent resurrection.

    def test_legacy_fit_temperature_comes_from_its_own_observations(self):
        model=ActuatorResponseModel("humidity")
        for t in range(61):model.observe_environment(float(t),30.)
        fit=dict(gain=.2,delay_s=6.,tau_s=12.,drift_per_s=0.,fitted_at=30.)
        model.fits[-1]=fit
        model.observe_environment(61.,40.)
        self.assertEqual(fit["temperature_reference"],30.)
        self.assertIsNone(model.usable_fit(-1))
        unknown=dict(gain=.2,delay_s=6.,tau_s=12.,drift_per_s=0.,fitted_at=-1000.)
        model.fits[1]=unknown
        self.assertIsNone(model.usable_fit(1))
        self.assertNotIn("temperature_reference",unknown)

    def test_context_change_preserves_observer_but_excludes_earlier_fit_samples(self):
        model=ActuatorResponseModel("humidity")
        model.set_regime(50.)
        model.observe_environment(0.,40.)
        model.transition(-1,0.,60.)
        pilot=model.pilot
        model.fits[-1]=dict(gain=.2,delay_s=6.,tau_s=12.,drift_per_s=0.,temperature_reference=40.)
        model.history=[(0.,1.,-1,1.,0)]
        model.observe_environment(2.,43.)
        self.assertIs(model.pilot,pilot)
        self.assertEqual(pilot["fit_start"],2.)
        self.assertEqual(model.temperature_fit_floor,2.)
        self.assertEqual(model.history,[(0.,1.,-1,1.,0)])
        self.assertEqual(model.generation,1)
        self.assertEqual(pilot["generation"],1)

    def test_new_temperature_fit_does_not_relabel_old_doses(self):
        model=ActuatorResponseModel("humidity")
        model.observe_environment(0.,40.)
        old=dict(gain=1.,delay_s=10.,tau_s=15.,drift_per_s=0.,temperature_reference=40.)
        model.fits[1]=old
        model.history=[(-1.,0.,1,1.,0)]
        model.observe_environment(1.,60.)
        new=dict(gain=.1,delay_s=10.,tau_s=15.,drift_per_s=0.,temperature_reference=60.)
        model.fits[1]=new
        model.models[(model.generation,1)]=new
        self.assertIs(model.models[(0,1)],old)
        self.assertIs(model.usable_fit(1),new)
        self.assertGreater(model.pending_effect(1.),.9)
        self.assertEqual(model.pending_effect(1.,for_prediction=True),0.)
        self.assertTrue(model.mist_response_pending(1.))

    def test_confirmed_dose_survives_sample_gap_without_integrating_unknown_time(self):
        model=ActuatorResponseModel("humidity")
        model.sample(0.,50.,1,100.,False)
        model.sample(1.,50.,1,100.,False)
        before=list(model.history)
        model.sample(40.,50.,0,0.,False)
        self.assertEqual(model.history,before)
        self.assertEqual(sum((b-a)*p for a,b,d,p,g in model.history),1.)
        self.assertTrue(model.mist_response_pending(40.))

    def test_seed_gap_does_not_invent_power_or_context_gain(self):
        c=SoftwarePairController("humidity")
        rows=self._dry_seed()
        rows.append(dict(now=60.,pv=27.2,temperature=60.,direction=0,output=0.))
        result=c.seed_drying_observations(rows)
        self.assertFalse(result["drying_response_observed"])
        self.assertFalse(c.response_model.fits)
        self.assertAlmostEqual(sum((b-a)*p for a,b,d,p,g in c.response_model.history if d==-1),170.)

    def test_temperature_context_edges_keep_finite_raw_humidity_control(self):
        for temperature in (20.,40.,60.):
            for target in (5.,50.,95.):
                c=SoftwarePairController("humidity")
                for t in range(90):
                    c.response_model.observe_environment(float(t),temperature)
                    d=c.step(now=float(t),pv=target,target=target)
                    self.assertIn(d["requested_direction"],(-1,0,1))
                    for key in ("duty","predicted_pv","integral"):
                        self.assertTrue(math.isfinite(d[key]))
                self.assertEqual(d["filtered_pv"],target)
                self.assertEqual(c.target,target)

    @staticmethod
    def _dry_seed(*, gain=.01, thermal=False):
        rows = []
        for t in range(-180,1):
            temperature = 40.+(.003*(t+180) if thermal else 0.)
            pv = 29.-gain*(t+180)
            if thermal:
                pv = 29.*math.exp(ActuatorResponseModel._log_saturation_pressure(40.)
                                 -ActuatorResponseModel._log_saturation_pressure(temperature))
            direction = -1 if t < -10 else 0
            rows.append(dict(now=float(t),pv=pv,temperature=temperature,
                             direction=direction,output=100. if direction else 0.))
        return rows

    def test_seed_recomputes_dry_response_without_restoring_commands_or_claimed_gain(self):
        c = SoftwarePairController("humidity")
        rows = self._dry_seed()
        result = c.seed_drying_observations(rows)
        self.assertTrue(result["drying_response_observed"])
        self.assertIsNone(c.target)
        self.assertEqual((c.direction,c.integral,c.credit),(0,0.,0.))
        self.assertFalse(c.response_model.fits)
        history = list(c.response_model.history)
        c.response_model.observe_environment(20.,40.)
        d = c.step(now=20.,pv=rows[-1]["pv"],target=25.)
        self.assertTrue(d["drying_feedback_observed"])
        self.assertIsNone(d["response_gain"])
        self.assertFalse(d["feedback_integral_learning"])
        self.assertEqual(c.response_model.history,history)
        self.assertIsNone(c.response_model.pilot)

    def test_seed_validation_is_atomic_and_zero_or_thermal_only_response_cannot_qualify(self):
        for rows in (self._dry_seed(gain=0),self._dry_seed(thermal=True)):
            c = SoftwarePairController("humidity")
            self.assertFalse(c.seed_drying_observations(rows)["drying_response_observed"])
        for invalid in (dict(pv=float("nan")),dict(now=-181.),dict(output=101.),
                        dict(direction=0,output=100.),dict(temperature=True)):
            c = SoftwarePairController("humidity")
            rows = self._dry_seed()
            rows[-1].update(invalid)
            with self.assertRaises(ValueError):
                c.seed_drying_observations(rows)
            self.assertFalse(c.response_model.history)
            self.assertIsNone(c.response_model.dry_feedback_evidence)

    def test_reacquiring_dry_pilot_cannot_deadlock_normal_pulse_credit(self):
        c = SoftwarePairController("humidity")
        c.step(now=0.,pv=26.5,target=25.)
        c.response_model.fits[-1] = dict(gain=.98,delay_s=6.,tau_s=6.,
                                        drift_per_s=.25,prediction_rejected=True)
        c.response_model.motion_samples=[(float(t),26.5) for t in range(-59,1)]
        c.response_model._fit=lambda pilot: None
        c.credit=5.
        active=0
        transitions=[]
        for t in range(1,241):
            c.response_model.observe_environment(float(t),40.)
            d=c.step(now=float(t),pv=26.5,target=25.,active_direction=active,
                     reported_output=100. if active else 0.)
            if d["requested_direction"] != active:
                active=d["requested_direction"]
                transitions.append((t,active))
                c.transition(active,float(t),reported_output=100. if active else 0.)
        self.assertGreaterEqual(sum(direction<0 for t,direction in transitions),3)
        self.assertEqual(c.integral,0.)  # Scheduling is not fabricated gain/response.
        for (a,direction),(b,_) in zip(transitions,transitions[1:]):
            self.assertGreaterEqual(b-a,5 if direction else 15)

    def test_unmodeled_feedback_integral_reduces_measured_dry_hold_offset(self):
        c=SoftwarePairController("humidity")
        c.seed_drying_observations(self._dry_seed())
        c.response_model._fit=lambda pilot: None  # Causal identification remains unavailable.
        active=0; pv=27.2; state=0.; outputs=[]; values=[]; learned=False
        for t in range(1,3601):
            outputs.append(float(active<0))
            delayed=outputs[-11] if len(outputs)>10 else 0.
            state+=(delayed-state)/8.
            pv+=.012-.05*state
            c.response_model.observe_environment(float(t),40.)
            d=c.step(now=float(t),pv=pv,target=25.,active_direction=active,
                     reported_output=100. if active else 0.)
            learned=learned or d["feedback_integral_learning"]
            if d["requested_direction"]!=active:
                active=d["requested_direction"]
                c.transition(active,float(t),reported_output=100. if active else 0.)
            if t>3000: values.append(pv)
        self.assertTrue(learned)
        self.assertFalse(c.response_model.fits)
        self.assertLess(abs(sum(values)/len(values)-25.),.45)
        self.assertGreater(min(values),24.5)

    def test_feedback_integral_freezes_for_blocked_output_and_unwinds_below_target(self):
        c=SoftwarePairController("humidity")
        c.seed_drying_observations(self._dry_seed())
        c.step(now=1.,pv=26.,target=25.)
        c.integral=-.3
        c.transition(-1,1.,reported_output=0.)
        for t in range(2,65):
            c.response_model.observe_environment(float(t),40.)
            d=c.step(now=float(t),pv=26.,target=25.,active_direction=-1,
                     reported_output=0.,output_block_reason="device_ceiling")
            self.assertFalse(d["feedback_integral_learning"])
        self.assertEqual(c.integral,-.3)
        c.transition(0,65.,reported_output=0.)
        d=c.step(now=66.,pv=24.8,target=25.)
        self.assertNotEqual(d["requested_direction"],-1)
        self.assertGreater(c.integral,-.3)

    def test_seeded_drying_cannot_bypass_unmodeled_mist_in_transit(self):
        c=SoftwarePairController("humidity")
        c.seed_drying_observations(self._dry_seed())
        c.step(now=1.,pv=27.,target=25.)
        c.response_model.history.append((0.,1.,1,1.,0))
        c.credit=10.
        c.response_model.observe_environment(2.,40.)
        d=c.step(now=2.,pv=27.,target=25.)
        self.assertEqual(d["requested_direction"],0)
        self.assertEqual(d["decision"],"wait_prior_response")

    def test_old_generation_unknown_mist_is_not_hidden_by_current_known_model(self):
        model=ActuatorResponseModel("humidity")
        model.history=[(0.,1.,1,1.,0)]
        model.generation=1
        model.fits[1]=dict(gain=.1,delay_s=1.,tau_s=2.,drift_per_s=0.)
        self.assertTrue(model.mist_response_pending(11.))
        self.assertFalse(model.mist_response_pending(181.))

    def test_settled_observed_dryer_does_not_veto_needed_opposite_correction(self):
        c=SoftwarePairController("humidity")
        c.seed_drying_observations(self._dry_seed())
        model=c.response_model
        model.command_target=25.
        model.latest_pv=24.8
        model.pilot=dict(direction=-1,phase="observe",off_time=0.)
        model.motion_samples=[(float(t),24.8) for t in range(61)]
        model.observe_environment(60.,40.)
        history=list(model.history)
        requested,reason=model.gate(1,0,60.)
        self.assertEqual(requested,1)
        self.assertEqual(reason,"dry_response_settled")
        self.assertIsNone(model.pilot)
        self.assertEqual(history,model.history)

    def test_unproductive_load_correction_has_finite_power_across_migration_and_apply(self):
        from control_update import migrate_controller
        c=SoftwarePairController("humidity")
        c.seed_drying_observations(self._dry_seed())
        c.response_model._fit=lambda pilot:None
        active=0; paused_at=None
        for t in range(1,1201):
            c.response_model.observe_environment(float(t),40.)
            d=c.step(now=float(t),pv=27.2,target=25.,active_direction=active,
                     reported_output=100. if active else 0.)
            if d["requested_direction"]!=active:
                active=d["requested_direction"]
                c.transition(active,float(t),reported_output=100. if active else 0.)
            if d["decision"]=="dry_progress_unconfirmed" and paused_at is None:
                paused_at=t
            if paused_at is not None:
                self.assertEqual(d["requested_direction"],0)
                self.assertIn("bounded correction paused",d["warning"])
            if t==800:
                spent=c.dry_load_follow["powered_s"]
                c=migrate_controller(c,sys.modules[SoftwarePairController.__module__])
                self.assertEqual(c.dry_load_follow["powered_s"],spent)
                c.reset(preserve_response=True)
        self.assertIsNotNone(paused_at)
        self.assertLess(paused_at,800)
        self.assertEqual(c.dry_load_follow["refills"],0)
        self.assertLessEqual(c.dry_load_follow["powered_s"],181.)
        spent=c.dry_load_follow["powered_s"]
        for t in range(1201,1231):
            c.response_model.observe_environment(float(t),40.)
            d=c.step(now=float(t),pv=27.2,target=25.1)
            self.assertEqual(d["requested_direction"],0)
        self.assertEqual(c.dry_load_follow["powered_s"],spent)
        self.assertGreater(c.integral,-.23)
        total=c.dry_load_follow["total_powered_s"]
        resumed=False
        for t in range(1231,1301):
            c.response_model.observe_environment(float(t),40.)
            d=c.step(now=float(t),pv=27.2,target=26.,active_direction=active,
                     reported_output=100. if active else 0.)
            if d["requested_direction"]!=active:
                active=d["requested_direction"]
                c.transition(active,float(t),reported_output=100. if active else 0.)
            resumed=resumed or active<0
        self.assertTrue(resumed)  # A newly relaxed goal gets one bounded chance.
        self.assertEqual(c.dry_load_follow["maximum_relaxed_target"],26.)
        self.assertGreater(c.dry_load_follow["total_powered_s"],total)
        previous=c.dry_load_follow["powered_s"]
        for t,target in ((1301,25.1),(1302,26.)):
            c.response_model.observe_environment(float(t),40.)
            c.step(now=float(t),pv=27.2,target=target,active_direction=active,
                   reported_output=100. if active else 0.)
            self.assertGreaterEqual(c.dry_load_follow["powered_s"],previous)

    def test_thermal_only_rh_decline_does_not_refund_load_budget(self):
        c=SoftwarePairController("humidity")
        model=c.response_model
        reference=model._log_saturation_pressure(40.)
        for t in range(301):
            temperature=40.+max(0.,t-120)*.002
            pv=27.2*math.exp(reference-model._log_saturation_pressure(temperature))
            model.observe_environment(float(t),temperature)
            model.motion_samples.append((float(t),pv))
            if t:model.history.append((float(t-1),float(t),-1,1.,0))
            c._account_dry_load(float(t))
            c._dry_load_following(float(t),25.)
        self.assertEqual(c.dry_load_follow["refills"],0)
        self.assertGreaterEqual(c.dry_load_follow["powered_s"],180.)
        self.assertEqual(c.dry_load_follow["total_powered_s"],c.dry_load_follow["powered_s"])

    def test_variable_temperature_cannot_bypass_historical_dry_budget(self):
        c=SoftwarePairController("humidity")
        c.seed_drying_observations(self._dry_seed())
        c.response_model._fit=lambda pilot:None
        active=0; paused=None
        for t in range(1,1001):
            c.response_model.observe_environment(float(t),40.+1.1*math.sin(t/8.))
            d=c.step(now=float(t),pv=27.2,target=25.,active_direction=active,
                     reported_output=100. if active else 0.,identification_allowed=False)
            if d["requested_direction"]!=active:
                active=d["requested_direction"]
                c.transition(active,float(t),reported_output=100. if active else 0.)
            if d["decision"]=="dry_progress_unconfirmed":paused=t
        self.assertIsNotNone(paused)
        self.assertEqual(active,0)
        self.assertGreater(c.integral,-.01)  # Only the initial fresh seed can learn.
        self.assertLessEqual(c.dry_load_follow["powered_s"],185.)
        self.assertEqual(c.dry_load_follow["refills"],0)

    def test_fresh_unknown_delayed_dryer_does_not_blindly_stack_near_target(self):
        c=SoftwarePairController("humidity")
        c.response_model._fit=lambda pilot:None
        active=0;pv=28.;state=0.;outputs=[];starts=[]
        for t in range(1,601):
            outputs.append(float(active<0))
            delayed=outputs[-61] if len(outputs)>60 else 0.
            state+=(delayed-state)/60.
            pv-=.5*state
            c.response_model.observe_environment(float(t),40.)
            d=c.step(now=float(t),pv=pv,target=25.,active_direction=active,
                     reported_output=100. if active else 0.)
            if d["requested_direction"]!=active:
                active=d["requested_direction"]
                if active<0:starts.append(t)
                c.transition(active,float(t),reported_output=100. if active else 0.)
        self.assertEqual(len(starts),1)
        self.assertGreater(pv,25.4)

    @staticmethod
    def _stale_40c_dry_correction():
        # R17 live 40->60 C / unchanged 10% target, after successful 40 C hold:
        # old correction clock spent, 154.704s local power left, 557.099s total.
        c=SoftwarePairController("humidity")
        c.target=10.;c.prior_direction=c.last_power_direction=-1
        c.integral=-.3396193;c.credit=2.5;c.last_transition=1727.4
        c.last_time=2604.;c.last_pv=13.35;c.dry_off_since=1727.4
        model=c.response_model
        model.set_regime(10.)
        model.environment_samples=[(float(t),60.1) for t in range(2514,2605)]
        model.motion_samples=[(float(t),13.35) for t in range(2424,2605)]
        model.history=[(1723.78,1727.4,-1,1.,0),(1727.4,2604.,0,0.,1)]
        model.last_observation=(2604.,0,0.,1)
        model.dry_feedback_evidence=dict(observed_at=1600.,response_at=1600.,pv=10.5,
            temperature=40.,observed_motion_per_power_s=.01)
        c.dry_load_follow=dict(generation=0,target=10.,temperature=40.,anchor=None,
            integral_floor=-.4,opened_at=1500.,refills=0,powered_s=25.296,
            total_powered_s=557.099,accounted_at=2604.,maximum_relaxed_target=10.,
            qualified_response_at=1600.)
        # Old unsupported pilot: a hot update must recover without resetting it.
        model.transition(-1,1723.78,13.35)
        model.transition(0,1727.4,13.35)
        model.pilot.update(unsupported=True,clean_retries=8)
        model._fit=lambda pilot:None
        return c

    def test_stale_wall_hot_migration_reacquires_new_temperature_without_old_proof(self):
        from control_update import migrate_controller
        c=self._stale_40c_dry_correction()
        history=list(c.response_model.history)
        c=migrate_controller(c,sys.modules[SoftwarePairController.__module__])
        c.response_model._fit=lambda pilot:None
        c.response_model.observe_environment(2605.,60.1)
        d=c.step(now=2605.,pv=13.35,target=10.)
        self.assertEqual(d["requested_direction"],-1)
        self.assertTrue(d["dry_context_reacquiring"])
        self.assertFalse(d["drying_feedback_observed"])
        self.assertFalse(d["feedback_integral_learning"])
        self.assertIsNone(d["response_gain"])
        self.assertFalse(d["dry_load_budget_exhausted"])
        self.assertEqual(c.integral,-.3396193)
        self.assertEqual(c.dry_load_follow["total_powered_s"],557.099)
        self.assertEqual(c.response_model.history[0],history[0])
        self.assertTrue(c.response_model.pilot["unsupported"])

    def test_new_context_frozen_dryer_has_finite_power_and_no_temperature_flip_refund(self):
        for pv in (13.35,30.):
            with self.subTest(pv=pv):
                c=self._stale_40c_dry_correction()
                active=0;starts=[]
                for t in range(2605,3906):
                    # A second settled temperature cannot grant another failed episode.
                    temperature=60.1 if t<3600 else 40.
                    c.response_model.observe_environment(float(t),temperature)
                    d=c.step(now=float(t),pv=pv,target=10.,active_direction=active,
                             reported_output=100. if active else 0.)
                    if d["requested_direction"]!=active:
                        active=d["requested_direction"]
                        if active<0:starts.append(t)
                        c.transition(active,float(t),reported_output=100. if active else 0.)
                self.assertTrue(starts)
                self.assertTrue(all(b-a>=100 for a,b in zip(starts,starts[1:])))
                self.assertLessEqual(c.dry_load_follow["total_powered_s"]-557.099,180.)
                self.assertEqual(c.dry_load_follow["context_reacquired_at"],2605.)
                self.assertTrue(d["dry_load_budget_exhausted"])
                self.assertEqual(active,0)

    def test_settled_60c_regulation_cycles_allow_bounded_reacquisition_without_proof(self):
        c=self._stale_40c_dry_correction()
        c.response_model.environment_samples=[(float(t),60.+.675*math.sin((t-2514)*2*math.pi/90.))
                                               for t in range(2514,2606)]
        d=c.step(now=2605.,pv=13.35,target=10.)
        self.assertEqual(d["requested_direction"],-1)
        self.assertFalse(c.response_model.quiet_environment(2605.))
        self.assertFalse(d["drying_feedback_observed"])
        self.assertFalse(d["feedback_integral_learning"])

    def test_context_grant_requires_settled_temperature_and_keeps_mist_tail_and_rest(self):
        for case in ("ramp","mist","rest"):
            with self.subTest(case=case):
                c=self._stale_40c_dry_correction()
                if case=="ramp":
                    c.response_model.environment_samples=[(float(t),58.+.03*(t-2514)) for t in range(2514,2605)]
                elif case=="mist":
                    c.response_model.history.append((2603.,2604.,1,1.,0))
                else:
                    c.dry_off_since=2604.
                    c.dry_rest_until=2634.
                temperature=c.response_model.environment_samples[-1][1]
                c.response_model.observe_environment(2605.,temperature)
                d=c.step(now=2605.,pv=13.35,target=10.)
                self.assertEqual(d["requested_direction"],0)
                self.assertEqual(c.dry_load_follow["total_powered_s"],557.099)
                if case!="rest":self.assertNotIn("context_reacquired_at",c.dry_load_follow)

    def test_context_reacquisition_thermal_only_decline_cannot_refund_or_claim_response(self):
        c=self._stale_40c_dry_correction()
        reference=c.response_model._log_saturation_pressure(60.1)
        active=0
        for t in range(2605,3606):
            temperature=60.1+.0007*(t-2605)
            pv=13.35*math.exp(reference-c.response_model._log_saturation_pressure(temperature))
            c.response_model.observe_environment(float(t),temperature)
            d=c.step(now=float(t),pv=pv,target=10.,active_direction=active,
                     reported_output=100. if active else 0.)
            if d["requested_direction"]!=active:
                active=d["requested_direction"]
                c.transition(active,float(t),reported_output=100. if active else 0.)
        self.assertEqual(c.dry_load_follow["refills"],0)
        self.assertEqual(c.dry_load_follow["context_reacquired_at"],2605.)
        self.assertFalse(d["drying_feedback_observed"])
        self.assertTrue(d["dry_load_budget_exhausted"])

    def test_new_context_real_response_qualifies_without_transferring_old_gain(self):
        c=self._stale_40c_dry_correction()
        active=0;pv=13.35;response=0.;outputs=[];observed=False
        for t in range(2605,3306):
            outputs.append(float(active<0))
            delayed=outputs[-13] if len(outputs)>12 else 0.
            response+=(delayed-response)/8.
            pv+=.003-.08*response
            c.response_model.observe_environment(float(t),60.1)
            d=c.step(now=float(t),pv=pv,target=10.,active_direction=active,
                     reported_output=100. if active else 0.)
            observed=observed or d["drying_feedback_observed"]
            if d["requested_direction"]!=active:
                active=d["requested_direction"]
                c.transition(active,float(t),reported_output=100. if active else 0.)
        self.assertTrue(observed)
        self.assertLess(pv,11.)
        self.assertGreater(pv,9.5)
        self.assertFalse(c.dry_load_follow["context_reacquiring"])
        self.assertFalse(c.response_model.fits)
        self.assertGreater(c.dry_load_follow["total_powered_s"],557.099)

    def test_cycling_feedback_rejects_every_thermal_only_sensor_lag_and_frozen_pv(self):
        for lag in (0.,10.,20.,30.,45.,60.,None):
            with self.subTest(lag=lag):
                model=ActuatorResponseModel("humidity")
                reference=model._log_saturation_pressure(60.)
                temperature=lambda t:60.+.85*math.sin(t*2*math.pi/90.)
                for t in range(-180,301):
                    pv=(20. if lag is None else 20.*math.exp(reference-model._log_saturation_pressure(temperature(t-lag))))
                    model.observe_environment(float(t),temperature(t))
                    on=100<=t<106
                    model.sample(float(t),pv,-1 if on else 0,100. if on else 0.,False)
                self.assertIsNone(model.dry_feedback_evidence)

    def test_delayed_real_drying_qualifies_under_bounded_heater_cycles(self):
        model=ActuatorResponseModel("humidity")
        reference=model._log_saturation_pressure(60.)
        temperature=lambda t:60.+.85*math.sin(t*2*math.pi/90.)
        for t in range(-180,301):
            pv=20.*math.exp(reference-model._log_saturation_pressure(temperature(t-20.)))
            pv-=.2*model._effect(t-100.,12.,8.,6.) if t>=100 else 0.
            model.observe_environment(float(t),temperature(t))
            on=100<=t<106
            model.sample(float(t),pv,-1 if on else 0,100. if on else 0.,False)
        self.assertIsNotNone(model.dry_feedback_evidence)
        self.assertTrue(model.dry_feedback_evidence["compensated_regulation"])
        self.assertFalse(model.dry_feedback_evidence["gain_identified"])
        self.assertFalse(model.fits)
        self.assertFalse(model.quiet_environment(300.))
        self.assertTrue(model.regulating_environment(300.))
        model.environment_samples=[p for p in model.environment_samples if not 270.<p[0]<280.]
        self.assertFalse(model.regulating_environment(300.))

    def test_current_heldout_fit_exits_reacquisition_and_old_fit_cannot(self):
        for fitted_at,expected in ((2500.,True),(2603.,False),(2700.,True)):
            with self.subTest(fitted_at=fitted_at):
                c=self._stale_40c_dry_correction()
                state=c.dry_load_follow
                state.update(context_reacquired_at=2600.,context_reacquiring=True)
                c.response_model.fits[-1]=dict(gain=.05,delay_s=12.,tau_s=8.,drift_per_s=0.,
                    fitted_at=fitted_at,training_end=fitted_at-1.,validation_kind="chronological_heldout",
                    temperature_reference=60.1)
                reacquiring=c._reacquire_dry_context(2605.,10.,13.35,0,False)
                self.assertEqual(reacquiring,expected)
                self.assertEqual(state["total_powered_s"],557.099)
                if not expected:
                    self.assertEqual(state["context_validated_fit_at"],2603.)


    @staticmethod
    def _thermal_fit_fixture(gain=.25, *, ramp=True, lag=10, seed=1):
        model = ActuatorResponseModel("humidity")
        pulses = [(25., 31., -1, 1., 0), (85., 91., -1, 1., 0), (145., 151., -1, 1., 0)]
        model.history = list(pulses)
        rng = random.Random(seed)
        temperature = lambda t: 30. + (.025*t if ramp else 0.) + .2*math.sin(2*math.pi*t/40)
        for t in range(-20, 241):
            model.observe_environment(float(t), temperature(t))
        reference = model._log_saturation_pressure(30.)
        samples = []
        for t in range(241):
            rh = 50.*math.exp(reference-model._log_saturation_pressure(temperature(t-lag))) - .005*t
            rh -= sum(gain*model._effect(t-a, 8., 12., b-a) for a, b, *_ in pulses)
            samples.append((float(t), rh+rng.uniform(-.015, .015)))
        pilot = dict(start=0., samples=samples, reported_power_s=18., power_samples=18,
                     direction=-1, generation=0)
        return model, pilot

    def test_ramp_compensation_collects_with_fresh_temperature_but_not_stale_or_gappy_data(self):
        c = SoftwarePairController("humidity")
        for t in range(91):
            c.response_model.observe_environment(t, 30+.03*t)
            d = c.step(now=t, pv=60, target=25, identification_allowed=False)
        self.assertTrue(d["effective_identification_allowed"])
        self.assertEqual(d["learning_gate_reason"], "temperature_ramp_compensated")
        self.assertFalse(c.response_model.compensation_ready(95))
        self.assertFalse(c.response_model.quiet_environment(95))
        c.response_model.environment_samples = [(t, v) for t, v in c.response_model.environment_samples if not 50<t<58]
        self.assertFalse(c.response_model.compensation_ready(90))

    def test_nonlinear_thermal_only_ramp_cannot_create_actuator_gain(self):
        for lag in (0, 10, 20):
            for seed in (1, 7):
                model, pilot = self._thermal_fit_fixture(0., lag=lag, seed=seed)
                self.assertIsNone(model._fit(pilot))

    def test_independent_pulses_remain_identifiable_during_a_temperature_ramp(self):
        model, pilot = self._thermal_fit_fixture()
        fit = model._fit(pilot)
        self.assertIsNotNone(fit)
        self.assertAlmostEqual(fit["gain"], .25, delta=.05)
        self.assertEqual(fit["validation_kind"], "chronological_heldout")
        self.assertLess(fit["validation_rmse"], .1)
        self.assertFalse(fit["passive_drift_confirmed"])
        self.assertEqual(fit["drift_per_s"], 0.)
        model.fits[-1] = fit
        history = list(model.history)
        model.adapt_moisture_loss(240, -.8, 1.)
        self.assertEqual(fit["drift_per_s"], 0.)
        for t in range(241, 361):
            model.observe_environment(t, model.environment_samples[-1][1])
        model.history.append((241.,360.,0,0.,model.generation))
        history=list(model.history)
        model.adapt_moisture_loss(360, -.01, 1.)
        self.assertTrue(fit["passive_drift_confirmed"])
        self.assertLess(fit["drift_per_s"], 0.)
        self.assertEqual(model.history, history)

    def test_heldout_outcomes_cannot_select_another_gain_or_delay(self):
        model, pilot = self._thermal_fit_fixture()
        self.assertIsNotNone(model._fit(pilot))
        selected = dict(model.last_fit_candidate)
        boundary = selected["training_end"]
        pilot["samples"] = [(t, v+2. if t > boundary else v) for t, v in pilot["samples"]]
        self.assertIsNone(model._fit(pilot))
        self.assertEqual(model.last_fit_candidate, selected)

    def test_thermal_fit_requires_all_lagged_temperature_coverage(self):
        for missing in ("all", "gap", "tail"):
            model, pilot = self._thermal_fit_fixture()
            if missing == "all":
                model.environment_samples = []
            elif missing == "gap":
                model.environment_samples = [(t, v) for t, v in model.environment_samples if not 95<t<105]
            else:
                model.environment_samples = [(t, v) for t, v in model.environment_samples if t<235]
            self.assertIsNone(model._fit(pilot))

    def test_constant_on_and_thermal_dose_collinearity_do_not_claim_identification(self):
        model, pilot = self._thermal_fit_fixture()
        model.history = [(0., 240., -1, 1., 0)]
        pilot["reported_power_s"] = 240.
        self.assertIsNone(model._fit(pilot))
        model, pilot = self._thermal_fit_fixture()
        times = [float(t) for t in range(-20, 241)]
        dose = model._dose_curve(times, [(a, b, p) for a, b, _, p, _ in model.history], 8., 12.)
        model.environment_samples = [(t, 30.+.2*effect) for t, effect in zip(times, dose)]
        reference = model._log_saturation_pressure(30.)
        pilot["samples"] = [(t, 50.*math.exp(reference-model._log_saturation_pressure(temp))-.25*effect)
                            for (t, temp), effect in zip(model.environment_samples, dose) if t>=0]
        self.assertIsNone(model._fit(pilot))

    def test_quiet_temperature_nuisance_has_constant_temperature_drift(self):
        model, pilot = self._thermal_fit_fixture(ramp=False)
        fit = model._fit(pilot)
        self.assertIsNotNone(fit)
        self.assertTrue(fit["passive_drift_confirmed"])
        self.assertAlmostEqual(fit["drift_per_s"], -.005, delta=.004)

    def test_dry_pump_rest_counts_reported_power_and_preserves_requested_shutdown(self):
        c = SoftwarePairController("humidity")
        c.step(now=0, pv=60, target=25)
        c.response_model.pilot = None
        c.response_model.fits[-1] = dict(gain=.9, delay_s=6., tau_s=6., drift_per_s=.2, prediction_rejected=True)
        c.transition(-1, 0, reported_output=0)
        for t in range(1, 11):
            c.step(now=t, pv=60, target=25, active_direction=-1, reported_output=0)
        self.assertIsNone(c.dry_power_since)
        for t in range(11, 1211):
            d = c.step(now=t, pv=60, target=25, active_direction=-1, reported_output=100)
            self.assertEqual(d["requested_direction"], -1)
        d = c.step(now=1211, pv=60, target=25, active_direction=-1, reported_output=100)
        self.assertEqual(d["decision"], "dry_pump_rest")
        self.assertEqual(d["requested_direction"], 0)
        c.transition(0, 1211, reported_output=0)
        c.reset(preserve_response=True)
        for t in range(1212, 1241):
            self.assertEqual(c.step(now=t, pv=60, target=25)["requested_direction"], 0)
        self.assertEqual(c.step(now=1241, pv=60, target=25)["requested_direction"], -1)
        self.assertEqual(c.dry_rest_until, 0.)

    def test_rejected_dry_fit_reacquires_only_from_normal_output_edges(self):
        model = ActuatorResponseModel("humidity")
        model.set_regime(40.)
        old = dict(gain=.9, delay_s=6., tau_s=6., drift_per_s=.2, prediction_rejected=True)
        model.fits[-1] = old
        model.models[(0, -1)] = old
        intervals = [(-100., 0., 1.)]+[(float(t), float(t+5), 1.) for t in (30, 65, 100, 140, 180)]
        model.history = [(-100., 0., -1, 1., 0)]
        model.last_observation = (0., -1, 1., 0)
        def value(t):
            return 55.-.001*t-.05*sum(model._effect(t-a, 6., 8., b-a) for a, b, _ in intervals)
        model.motion_samples = [(float(t), value(t)) for t in range(-60, 1)]
        for t in range(-120, 1):
            model.observe_environment(t, 40.)
        model.transition(0, 0., value(0))
        model.output_edge(0., 0, 0)
        self.assertIs(model.fits[-1], old)
        self.assertTrue(model.pilot["reacquiring"])
        previous = 0
        for t in range(1, 301):
            active = -1 if any(a <= t < b for a, b, _ in intervals) else 0
            model.observe_environment(t, 40.)
            if active != previous:
                model.transition(active, t, value(t))
                model.output_edge(t, active, 100 if active else 0)
            model.sample(t, value(t), active, 100 if active else 0, True)
            previous = active
        self.assertIsNotNone(model.usable_fit(-1))
        self.assertAlmostEqual(model.fits[-1]["gain"], .05, delta=.02)
        self.assertEqual(len(model.fit_archive), 1)
        self.assertEqual(model.fit_archive[0]["fit"], old)
        self.assertGreater(sum((b-a)*p for a, b, _, p, _ in model.history), 120.)

    @staticmethod
    def _unknown_plant(kind, *, gain, delay_s=8, tau_s=10, duration=2400, blocked_s=0):
        rng = random.Random(91)
        target, ambient, pv = (20., 25., 21.) if kind == "temperature" else (50., 35., 49.)
        controller = SoftwarePairController(kind)
        queue, up, down, active = [0] * delay_s, 0., 0., 0
        values, switches = [], []
        for now in range(duration):
            if kind == "humidity":
                controller.response_model.observe_environment(now, 25.)
            d = controller.step(now=now, pv=round((pv + rng.gauss(0, .03)) * 10) / 10,
                                target=target, active_direction=active,
                                reported_output=100 if active else 0,
                                identification_allowed=now >= blocked_s)
            if d["requested_direction"] != active:
                if switches and not d["force_stop"]:
                    expected_dwell = controller.minimum_off_s(d["requested_direction"]) if active==0 else 1 if active > 0 else 5
                    assert now - switches[-1][0] >= expected_dwell, "Ordinary pulse violated dwell"
                active = d["requested_direction"]
                controller.transition(active, now, reported_output=100 if active else 0)
                switches.append((now, active))
            queue.append(active)
            delivered = queue.pop(0)
            up += ((delivered > 0) - up) / tau_s
            down += ((delivered < 0) - down) / tau_s
            pv += (.01 if kind == "temperature" else .001) * (ambient - pv) + gain * (up - down)
            values.append(pv)
        return controller, values, switches

    def test_far_target_requests_immediate_direction(self):
        for pv, expected in ((20, 1), (80, -1)):
            c = SoftwarePairController("temperature")
            self.assertEqual(c.step(now=0, pv=pv, target=70)["requested_direction"], expected)

    def test_minimum_on_and_off_dwell_and_hard_limit_override(self):
        c = SoftwarePairController("temperature")
        c.step(now=0, pv=60, target=70)
        c.transition(1, 0)
        self.assertEqual(c.step(now=1, pv=70.2, target=70, active_direction=1, reported_output=100)["requested_direction"], 0)
        hard = c.step(now=2, pv=70.5, target=70, active_direction=1, reported_output=100)
        self.assertEqual(hard["requested_direction"], 0)
        self.assertTrue(hard["force_stop"])
        c.transition(0, 2)
        self.assertEqual(c.step(now=3, pv=65, target=70)["requested_direction"], 0)
        self.assertEqual(c.step(now=6.99, pv=65, target=70)["requested_direction"], 0)
        self.assertEqual(c.step(now=7, pv=65, target=70)["requested_direction"], 1)

    def test_humidifier_one_second_pilot_and_five_second_off(self):
        c = SoftwarePairController("humidity")
        self.assertEqual(c.step(now=0, pv=40, target=50)["requested_direction"], 1)
        c.transition(1, 0, reported_output=100)
        ended = c.step(now=1, pv=40, target=50, active_direction=1, reported_output=100)
        self.assertEqual(ended["requested_direction"], 0)
        self.assertEqual(ended["decision"], "mist_dose_complete")
        self.assertFalse(ended["force_stop"])
        self.assertEqual(c.response_model.pilot["reported_power_s"], 1.)
        c.transition(0, 1, reported_output=0)
        self.assertEqual(c.step(now=2, pv=40, target=50)["requested_direction"], 0)
        self.assertEqual(c.response_model.pilot["reported_power_s"], 1.)
        # Isolate the normal dwell from the deliberately longer pilot
        # observation gate: a learned actuator may next correct at t=6.
        c.response_model.pilot = None
        c.response_model.unknown_directions.clear()
        for now in range(3,6):
            self.assertEqual(c.step(now=now, pv=40, target=50)["requested_direction"], 0)
        self.assertEqual(c.step(now=6, pv=40, target=50)["requested_direction"], 1)

    def test_mist_approach_uses_pending_dose_budget_and_stays_short(self):
        c = SoftwarePairController("humidity")
        model = c.response_model
        model.observe_environment(0, 40)
        c.step(now=0, pv=40, target=70)
        c.transition(1, 0, reported_output=100)
        c.step(now=1, pv=40, target=70, active_direction=1, reported_output=100)
        c.transition(0, 1, reported_output=0)
        for t in range(2, 17):
            model.observe_environment(t, 40)
            result = c.step(now=t, pv=40, target=70)
            if t < 16:
                self.assertEqual(result["requested_direction"], 0)
        self.assertEqual(result["requested_direction"], 1)
        self.assertEqual(result["decision"], "bounded_mist_approach")
        # A near-target draft cannot consume another full invisible dose.
        model.set_regime(43)
        model.latest_pv = 41
        self.assertEqual(model.gate(1, 0, 16, pulse_s=1)[0], 0)

    def test_acknowledged_subpoll_pulse_is_not_lost_from_energy_history(self):
        c = SoftwarePairController("humidity")
        c.step(now=0, pv=40, target=70)
        c.transition(1, .1, reported_output=100)
        c.transition(0, 1.1, reported_output=0)
        self.assertAlmostEqual(c.response_model.pilot["reported_power_s"], 1.)
        self.assertAlmostEqual(sum((b-a)*p for a,b,d,p,g in c.response_model.history if d==1),1.)

    def test_mist_second_is_measured_after_controller_output_starts(self):
        c=SoftwarePairController("humidity")
        c.step(now=0,pv=40,target=70)
        c.transition(1,0,reported_output=0)
        for t in (1,2):
            d=c.step(now=t,pv=40,target=70,active_direction=1,reported_output=0)
            self.assertEqual(d["requested_direction"],1)
            self.assertEqual(d["decision"],"await_mist_output")
        self.assertEqual(c.step(now=3,pv=40,target=70,active_direction=1,reported_output=100)["requested_direction"],1)
        self.assertEqual(c.step(now=4,pv=40,target=70,active_direction=1,reported_output=100)["requested_direction"],0)
        self.assertAlmostEqual(c.response_model.pilot["reported_power_s"],1.)

    def test_temperature_nuisance_is_removed_without_losing_real_mist_response(self):
        for gain in (0.,.8):
            model=ActuatorResponseModel("humidity")
            pulses=[(0.,1.,1,1.,0),(30.,31.,1,1.,0),(60.,61.,1,1.,0)]
            model.history=pulses
            samples=[]
            import math
            for t in range(301):
                model.observe_environment(t,40+.3*math.sin(2*math.pi*t/40))
                rh=50-.8*.3*math.sin(2*math.pi*(t-10)/40)
                rh+=sum(gain*model._effect(t-a,20,16,b-a) for a,b,*_ in pulses)
                samples.append((float(t),round(rh,1)))
            pilot=dict(samples=samples,reported_power_s=3.,power_samples=3,direction=1,generation=0)
            fit=model._fit(pilot)
            if gain==0:
                self.assertIsNone(fit)
            else:
                self.assertIsNotNone(fit)
                self.assertAlmostEqual(fit["gain"],gain,delta=.25)

    def test_small_temperature_cycle_continues_compensated_learning(self):
        c=SoftwarePairController("humidity")
        import math
        for t in range(91):
            c.response_model.observe_environment(t,40+.2*math.sin(t/10))
            d=c.step(now=t,pv=40,target=70,identification_allowed=False)
        self.assertTrue(d["effective_identification_allowed"])
        self.assertEqual(d["learning_gate_reason"],"temperature_small_cycle_compensated")

    def test_fast_humidity_rise_coasts_before_reaching_target(self):
        c=SoftwarePairController("humidity")
        c.response_model.unknown_directions.clear()
        c.step(now=0,pv=60,target=70)
        c.slope=.2
        d=c.step(now=1,pv=60.2,target=70)
        self.assertEqual(d["requested_direction"],0)
        self.assertEqual(d["decision"],"mist_coast_to_target")

    def test_coasting_does_not_accumulate_a_burst_of_mist_credit(self):
        c=SoftwarePairController("humidity")
        c.response_model.unknown_directions.clear()
        c.step(now=0,pv=60,target=70)
        c.slope=.2
        c.credit=10.
        d=c.step(now=1,pv=60.2,target=70)
        self.assertEqual(d["decision"],"mist_coast_to_target")
        self.assertLessEqual(c.credit,c.tuning.pulse_credit_s)

    def test_identified_moisture_response_keeps_integral_learning_between_pulses(self):
        c=SoftwarePairController("humidity")
        c.step(now=0,pv=69,target=70)
        c.response_model.pilot=None
        c.response_model.fits[1]=dict(gain=1.,delay_s=10.,tau_s=16.,drift_per_s=-.04)
        c.response_seen=False
        d=c.step(now=1,pv=69,target=70)
        self.assertTrue(d["learning"])
        self.assertGreater(c.integral,0)

    def test_low_load_40c_maintenance_uses_short_heater_dose_with_ten_second_off(self):
        c=SoftwarePairController("temperature")
        c.step(now=0,pv=40,target=40)
        c.integral=-.4
        c.response_model.fits[1]=dict(gain=.13,delay_s=6.,tau_s=7.,drift_per_s=-.005)
        c.transition(1,0,reported_output=100)
        d=c.step(now=1,pv=40,target=40,active_direction=1,reported_output=100)
        self.assertEqual(d["requested_direction"],0)
        self.assertIn(d["decision"],("direction_change","pulse_off"))
        self.assertEqual(d["min_on_s"],1.)
        self.assertEqual(d["min_off_s"],5.)

    def test_warming_and_high_temperature_keep_normal_heating_authority(self):
        for pv,target in ((38.,40.),(69.8,70.)):
            c=SoftwarePairController("temperature")
            c.step(now=0,pv=pv,target=target)
            c.transition(1,0,reported_output=100)
            d=c.step(now=1,pv=pv,target=target,active_direction=1,reported_output=100)
            self.assertEqual(d["requested_direction"],1)
            self.assertEqual(d["min_on_s"],1.)

    def test_historical_mist_reference_never_replaces_measured_local_response(self):
        c=SoftwarePairController("humidity")
        c.step(now=0,pv=70,target=95)
        model=c.response_model
        model.observe_environment(1,40.)
        model.history=[(-10.,-9.,1,1.,0)]
        model.fits[1]=dict(gain=7.4,delay_s=20.,tau_s=8.,drift_per_s=-.15,
                           temperature_reference=40.,fitted_at=0.,validation_kind="chronological_heldout")
        measured=model.fits[1]
        d=c.step(now=1,pv=70,target=95)
        self.assertNotEqual(d["response_status"],"historical_prior")
        self.assertAlmostEqual(d["response_gain"],7.4)
        self.assertIs(model.fits[1],measured)
        self.assertIn((-10.,-9.,1,1.,0),model.history)
        self.assertIsNone(model.pilot)

    def test_warm_reference_is_not_used_for_cold_or_low_humidity(self):
        for temperature,target in ((28.,95.),(40.,70.)):
            c=SoftwarePairController("humidity")
            c.response_model.observe_environment(0,temperature)
            d=c.step(now=0,pv=70,target=target)
            self.assertNotEqual(d["response_status"],"historical_prior")
            self.assertFalse(c.response_model.fits)

    def test_heater_maintenance_pulse_tracks_moderate_load(self):
        c=SoftwarePairController("temperature")
        c.step(now=0,pv=40,target=40)
        c.integral=.18
        c.response_model.fits[1]=dict(gain=.13,delay_s=6.,tau_s=7.,drift_per_s=-.005)
        c.transition(1,0,reported_output=100)
        d=c.step(now=1,pv=40,target=40,active_direction=1,reported_output=100)
        self.assertFalse(c.short_heat_maintenance)
        self.assertEqual(d["min_on_s"],1.)
        self.assertEqual(d["requested_direction"],1)

    def test_high_humidity_approach_has_more_capacity_than_fixed_one_second_mist(self):
        c=SoftwarePairController("humidity")
        c.response_model.observe_environment(0,40.)
        d=c.step(now=0,pv=82,target=95)
        self.assertEqual(d["min_on_s"],3.)
        self.assertEqual(d["min_off_s"],5.)
        self.assertEqual(d["response_status"],"historical_prior")
        self.assertFalse(d["learning"])
        self.assertIsNone(d["gain_estimate"])
        self.assertFalse(c.response_model.fits[1]["gain_identified"])

    def test_high_humidity_maintenance_keeps_required_capacity_near_target(self):
        c=SoftwarePairController("humidity")
        c.response_model.observe_environment(0,40.)
        c.step(now=0,pv=82,target=95)
        c.response_model.fits[1]["drift_per_s"]=-.3
        c.integral=.12
        d=c.step(now=1,pv=94.8,target=95)
        self.assertGreaterEqual(d["min_on_s"],1.)
        self.assertLessEqual(d["min_on_s"],3.)
        self.assertEqual(d["min_off_s"],5.)

    def test_far_pump_runs_continuously_and_near_target_keeps_dwell(self):
        c=SoftwarePairController("humidity")
        c.response_model.observe_environment(0,40.)
        c.step(now=0,pv=80,target=25)
        c.transition(-1,0,reported_output=100)
        for t in range(1,66):
            d=c.step(now=t,pv=80,target=25,active_direction=-1,reported_output=100)
            self.assertEqual(d["requested_direction"],-1)
            self.assertEqual(d["decision"],"drying_approach")
        c.response_model.latest_pv=30.
        d=c.step(now=66,pv=30,target=25,active_direction=-1,reported_output=100)
        self.assertEqual(d["requested_direction"],0)
        c.transition(0,66,reported_output=0)
        for t in range(67,76):
            c.response_model.observe_environment(t,40.)
            d=c.step(now=t,pv=80,target=25)
            self.assertEqual(d["requested_direction"],0)
        d=c.step(now=76,pv=80,target=25)
        self.assertEqual(d["requested_direction"],-1)
        self.assertEqual(d["decision"],"drying_approach")
        self.assertEqual(d["min_off_s"],10.)

    def test_warm_start_near_40c_uses_observed_low_load_prior(self):
        c=SoftwarePairController("temperature")
        d=c.step(now=0,pv=40,target=40)
        self.assertAlmostEqual(d["demand"],.12)

    def test_drying_model_is_rejected_by_later_powered_evidence_without_erasing_history(self):
        model=ActuatorResponseModel("humidity")
        fit=dict(gain=.986846,delay_s=6.,tau_s=6.,drift_per_s=.248,fitted_at=-100.,temperature_reference=40.)
        model.fits[-1]=fit
        model.models[(0,-1)]=fit
        model.history=[(-300.,0.,-1,1.,0)]
        model.last_observation=(0.,-1,1.,0)
        for t in range(-60,0):model.observe_environment(float(t),40.)
        for t in range(66):
            model.observe_environment(t,40.)
            model.sample(t,63.-.02*t,-1,100.,True)
        self.assertTrue(fit["prediction_rejected"])
        self.assertEqual(fit["rejection_reason"],"Powered response no longer predicts observed humidity")
        self.assertIsNone(model.forecast(65,61.7,-1))
        self.assertIsNone(model.usable_fit(-1))
        self.assertAlmostEqual(model.local_rate(65),-.02)
        self.assertGreater(sum((b-a)*p for a,b,d,p,g in model.history),350.)
        self.assertIs(model.models[(0,-1)],fit)

    def test_correct_drying_model_remains_usable_during_continuous_output(self):
        model=ActuatorResponseModel("humidity")
        fit=dict(gain=.05,delay_s=6.,tau_s=6.,drift_per_s=.01,fitted_at=-100.,temperature_reference=40.)
        model.fits[-1]=fit
        model.history=[(-300.,0.,-1,1.,0)]
        model.last_observation=(0.,-1,1.,0)
        for t in range(-60,0):model.observe_environment(float(t),40.)
        for t in range(121):
            model.observe_environment(t,40.)
            model.sample(t,60.-.04*t,-1,100.,True)
        self.assertFalse(fit.get("prediction_rejected",False))
        self.assertIs(model.usable_fit(-1),fit)

    def test_r19_shaped_negative_integral_never_drives_fitted_dryer_at_raw_goal(self):
        from control_update import migrate_controller
        for pv in (10.,9.45):
            for active in (0,-1):
                with self.subTest(pv=pv,active=active):
                    c=SoftwarePairController("humidity")
                    c.target=10.;c.last_time=100.;c.last_pv=pv
                    c.integral=-.54464;c.credit=2.5;c.prior_direction=-1
                    c.last_transition=100.;c.last_power_direction=-1
                    fit=dict(gain=.1399194,delay_s=6.,tau_s=2.,drift_per_s=.04855,
                             fitted_at=20.,temperature_reference=60.)
                    c.response_model.fits[-1]=fit
                    c.response_model.last_fit_candidate=dict(fit,drift_per_s=.001115)
                    c.response_model.history=[(90.,100.,-1,1.,0)]
                    c.response_model.last_observation=(100.,active,float(bool(active)),0)
                    for t in range(11,102):c.response_model.observe_environment(float(t),60.)
                    c=migrate_controller(c,sys.modules[SoftwarePairController.__module__])
                    original=c.integral
                    d=c.step(now=101.,pv=pv,target=10.,active_direction=active,
                             reported_output=100. if active else 0.)
                    self.assertEqual(d["requested_direction"],0)
                    self.assertGreater(c.integral,-.55)
                    self.assertLess(abs(c.integral-original),.01)
                    self.assertAlmostEqual(c.response_model.fits[-1]["drift_per_s"],.001115)
                    self.assertTrue(any(direction<0 and power>0 for _,_,direction,power,_ in c.response_model.history))

    def test_short_pulse_failed_response_rejects_gain_without_inventing_ingress(self):
        model=ActuatorResponseModel("humidity")
        fit=dict(gain=.14,delay_s=6.,tau_s=2.,drift_per_s=.001,fitted_at=-100.,temperature_reference=60.)
        model.fits[-1]=fit
        for t in range(-90,0):model.observe_environment(float(t),60.)
        for t in range(181):
            on=t%12<5
            model.observe_environment(float(t),60.)
            model.sample(float(t),13.35,-1 if on else 0,100. if on else 0.,True)
            model.adapt_moisture_loss(float(t),0.,1.)
        self.assertTrue(fit["prediction_rejected"])
        self.assertLessEqual(fit["drift_per_s"],.001)
        self.assertTrue(any(direction==0 for _,_,direction,_,_ in model.history))
        self.assertTrue(any(direction==-1 and power>0 for _,_,direction,power,_ in model.history))

    def test_dry_ingress_adapts_only_after_observed_off_and_settled_tail(self):
        model=ActuatorResponseModel("humidity")
        fit=dict(gain=.14,delay_s=6.,tau_s=2.,drift_per_s=0.,fitted_at=-100.,temperature_reference=60.)
        model.fits[-1]=fit
        for t in range(301):
            model.observe_environment(float(t),60.)
            model.sample(float(t),13.+.01*t,0,0.,True)
            model.adapt_moisture_loss(float(t),.01,1.)
            if t<85:self.assertEqual(fit["drift_per_s"],0.)
        self.assertGreater(fit["drift_per_s"],.008)
        self.assertIn("passive_drift_observed_at",fit)
        self.assertFalse(fit.get("prediction_rejected",False))

    def test_pulsed_dryer_validation_distinguishes_healthy_gain_from_weak_effect_under_cycles(self):
        for actual_gain in (0.,.02,.14):
            with self.subTest(actual_gain=actual_gain):
                model=ActuatorResponseModel("humidity")
                fit=dict(gain=.14,delay_s=6.,tau_s=2.,drift_per_s=.01,fitted_at=-100.,temperature_reference=60.)
                model.fits[-1]=fit
                temperature=lambda t:60.+.85*math.sin(t*2*math.pi/90.)
                reference=model._log_saturation_pressure(60.)
                for t in range(-90,0):model.observe_environment(float(t),temperature(t))
                for t in range(181):
                    effect=sum(model._effect(t-start,6.,2.,5.) for start in range(0,t+1,12))
                    pv=(20.+.01*t-actual_gain*effect)*math.exp(reference-model._log_saturation_pressure(temperature(t-20)))
                    on=t%12<5
                    model.observe_environment(float(t),temperature(t))
                    model.sample(float(t),pv,-1 if on else 0,100. if on else 0.,True)
                    model.adapt_moisture_loss(float(t),0.,1.)
                self.assertEqual(bool(fit.get("prediction_rejected")),actual_gain<.14)
                self.assertLessEqual(fit["drift_per_s"],.01)

    def test_large_temperature_transient_is_not_claimed_as_powered_model_failure(self):
        model=ActuatorResponseModel("humidity")
        fit=dict(gain=.9,delay_s=6.,tau_s=6.,drift_per_s=.2,fitted_at=-100.,temperature_reference=40.)
        model.fits[-1]=fit
        model.history=[(-300.,0.,-1,1.,0)]
        model.last_observation=(0.,-1,1.,0)
        for t in range(81):
            model.observe_environment(t,40.+.1*t)
            model.sample(t,60.-.02*t,-1,100.,True)
        self.assertFalse(fit.get("prediction_rejected",False))
        self.assertTrue(fit["temperature_context_rejected"])

    def test_local_drying_coasts_using_measured_trend_and_preserves_dwell(self):
        c=SoftwarePairController("humidity")
        c.step(now=0,pv=26.1,target=25.)
        c.response_model.fits[-1]=dict(gain=.98,delay_s=6.,tau_s=6.,drift_per_s=.25,
                                      prediction_rejected=True)
        c.response_model.motion_samples=[(float(t),26.1-.01*t) for t in range(60)]
        c.last_time,c.last_pv=59.,25.51
        c.integral=-.1
        c.transition(-1,0,reported_output=100)
        d=c.step(now=60,pv=25.5,target=25.,active_direction=-1,reported_output=100)
        self.assertEqual(d["response_status"],"local_rate")
        self.assertEqual(d["decision"],"dry_coast_to_target")
        self.assertEqual(d["requested_direction"],0)
        self.assertFalse(d["force_stop"])
        self.assertIsNone(d["response_gain"])
        self.assertEqual(d["min_off_s"],15.)
        self.assertEqual(d["pending_response"],0.)

    def test_local_drying_retains_far_approach_and_observes_near_target(self):
        c=SoftwarePairController("humidity")
        c.step(now=0,pv=60.,target=25.)
        c.response_model.fits[-1]=dict(gain=.98,delay_s=6.,tau_s=6.,drift_per_s=.25,
                                      prediction_rejected=True)
        c.transition(-1,0,reported_output=100)
        c.last_time,c.last_pv=29.,60.
        d=c.step(now=30,pv=60.,target=25.,active_direction=-1,reported_output=100)
        self.assertEqual(d["requested_direction"],-1)
        c.last_time,c.last_pv=30.,29.
        c.response_model.motion_samples=[(float(t),29.) for t in range(31)]
        d=c.step(now=31,pv=29.,target=25.,active_direction=-1,reported_output=100)
        self.assertEqual(d["requested_direction"],0)
        self.assertEqual(d["decision"],"local_dry_observe")
        c.transition(0,31,reported_output=0)
        c.credit=10.
        for t in range(32,46):
            d=c.step(now=t,pv=29.,target=25.)
            self.assertEqual(d["requested_direction"],0)
        self.assertEqual(c.step(now=46,pv=29.,target=25.)["requested_direction"],-1)

    def test_new_warm_prior_is_bumpless_for_existing_hold(self):
        c=SoftwarePairController("temperature")
        c.target=40.
        c.last_time=0.
        c.last_pv=40.
        c.prior_direction=1
        c.integral=-.4
        d=c.step(now=1,pv=40,target=40)
        self.assertAlmostEqual(d["demand"],.15,places=5)

    def test_moisture_loss_adapts_instead_of_preserving_approach_bias(self):
        model=ActuatorResponseModel("humidity")
        model.fits[1]=dict(gain=.8,delay_s=30.,tau_s=30.,drift_per_s=-.005,temperature_reference=40.)
        for t in range(600):
            model.observe_environment(t, 40.)
            model.history=[(-900.,float(t),1,.05,0)]
            model.adapt_moisture_loss(t,0.,1.)
        self.assertAlmostEqual(model.fits[1]["drift_per_s"],-.04,delta=.001)
        self.assertAlmostEqual(model.forecast(599.,70.,1),70.,delta=.1)

    def test_dryer_pilot_and_heater_on_interval_remain_five_seconds(self):
        for kind, direction, pv, target in (("humidity", -1, 54, 50), ("temperature", 1, 60, 70)):
            c = SoftwarePairController(kind)
            c.step(now=0, pv=pv, target=target)
            c.transition(direction, 0)
            for now in (1, 2, 3, 4):
                result = c.step(now=now, pv=pv, target=target, active_direction=direction, reported_output=100)
                self.assertEqual(result["requested_direction"], direction)
                self.assertEqual(result["min_dwell_s"], 5. if kind=="humidity" else 0.)
            if kind == "humidity":
                self.assertEqual(c.step(now=5, pv=pv, target=target, active_direction=direction,
                                       reported_output=100)["requested_direction"], 0)

    def test_learning_freezes_when_enabled_output_is_not_produced(self):
        c = SoftwarePairController("temperature")
        c.step(now=0, pv=69.6, target=70)
        c.transition(1, 0)
        for t in range(1, 10):
            d = c.step(now=t, pv=69.6, target=70, active_direction=1, reported_output=0)
            self.assertFalse(d["learning"])
        self.assertEqual(c.integral, 0)
        self.assertEqual(c.credit, 0)
        self.assertEqual(d["warning"], "Enabled output is not responding")
        d = c.step(now=10, pv=69.6, target=70, active_direction=1, reported_output=100)
        self.assertTrue(d["learning"])
        self.assertGreater(c.integral, 0)
        self.assertEqual(d["warning"], "")

    def test_humidity_identification_freezes_during_temperature_transient(self):
        c = SoftwarePairController("humidity")
        c.step(now=0, pv=49, target=50)
        for t in range(1, 10):
            d = c.step(now=t, pv=49, target=50, identification_allowed=False)
        self.assertEqual(c.integral, 0)
        self.assertEqual(d["identification"], "provisional")
        self.assertFalse(d["learning"])

    def test_target_change_clears_integral_but_keeps_physical_trend(self):
        c = SoftwarePairController("temperature")
        c.step(now=0, pv=69, target=70)
        c.step(now=1, pv=69.1, target=70)
        c.integral, c.credit = .7, 9
        d = c.step(now=2, pv=69.1, target=50)
        self.assertEqual(d["integral"], 0)
        self.assertGreater(d["rate_per_s"], 0)
        self.assertEqual(d["requested_direction"], -1)

    def test_target_change_keeps_pending_moisture_dose_and_observation(self):
        c = SoftwarePairController("humidity")
        c.step(now=0, pv=49, target=50)
        c.transition(1, 0)
        c.step(now=1, pv=49, target=50, active_direction=1, reported_output=100)
        c.transition(0, 5)
        response_model = c.response_model
        c.integral = .6
        d = c.step(now=6, pv=49.2, target=60)
        self.assertIs(c.response_model, response_model)
        self.assertEqual(c.integral, 0)
        self.assertEqual(d["requested_direction"], 0)
        self.assertEqual(d["decision"], "observe_response")

    def test_unidentified_humidity_has_no_idle_excitation(self):
        c = SoftwarePairController("humidity")
        for now in range(120):
            d = c.step(now=now, pv=50, target=50)
            self.assertEqual(d["requested_direction"], 0)
        self.assertIsNone(c.response_model.pilot)

    def test_no_reported_response_uses_bounded_pulses_and_warning(self):
        c = SoftwarePairController("humidity")
        active, starts, stops = 0, [], []
        for now in range(150):
            d = c.step(now=now, pv=49, target=50, active_direction=active, reported_output=0)
            if d["requested_direction"] != active:
                active = d["requested_direction"]
                c.transition(active, now)
                (starts if active else stops).append(now)
        self.assertEqual(len(starts), 1)
        for start, stop in zip(starts, stops):
            self.assertLessEqual(stop - start, 5)
        self.assertEqual(c.response_model.fits, {})
        self.assertEqual(c.integral, 0)

    def test_slow_response_requires_causal_observation_before_full_control(self):
        c = SoftwarePairController("humidity")
        pv, response, active = 49., 0., 0
        history = [0.] * 60
        starts = 0
        first_fit = None
        values = []
        for now in range(600):
            c.response_model.observe_environment(now, 25.)
            d = c.step(now=now, pv=round(pv * 10) / 10, target=50,
                       active_direction=active, reported_output=100 if active else 0)
            if active != d["requested_direction"]:
                active = d["requested_direction"]
                starts += int(active != 0)
                c.transition(active, now)
            history.append(max(0, active))
            response += (history.pop(0) - response) / 60.
            pv += .001 * (35 - pv) + .5 * response
            values.append(pv)
            if c.response_model.fits and first_fit is None:
                first_fit = now
            if now < 120:
                self.assertLessEqual(starts, 1)
        # Two-second pilots need longer causal observation. The original first
        # six-minute excursion bound remains unchanged; continue the same plant
        # to prove the conservative gate eventually learns a plausible response.
        self.assertIsNotNone(first_fit)
        self.assertGreaterEqual(first_fit, 360)
        self.assertGreaterEqual(c.response_model.fits[1]["delay_s"], 30)
        self.assertGreaterEqual(c.response_model.fits[1]["gain"], .2)
        self.assertLessEqual(c.response_model.fits[1]["gain"], 1.)
        self.assertLess(max(values[:360]) - min(values[:360]), 5)
        self.assertGreater(starts, 1)

    def test_short_humidifier_pilot_cannot_grant_gain_from_one_weak_dose(self):
        model = ActuatorResponseModel("humidity")
        for t in range(-20, 101):
            model.observe_environment(t, 25.)
        for length, expected in ((2., False), (4., True)):
            pilot = dict(samples=[(float(t), 50 + .01*t + .3*model._effect(t, 8, 12, length))
                                  for t in range(101)], reported_power_s=length,
                         power_samples=int(length), direction=1)
            self.assertEqual(model._fit(pilot) is not None, expected)

    def test_long_response_forecast_balances_steady_load_and_tail(self):
        model = ActuatorResponseModel("humidity")
        model.fits[1] = dict(gain=.5, delay_s=60., tau_s=60., drift_per_s=-.015)
        model.history = [(-900., 0., 1, .03, model.generation)]
        # At a steady 3% actuator load, the full delayed tail exactly offsets
        # passive loss over its mean residence time. A 45s forecast cap invents
        # a +1.125%RH future rise and produces systematic real under-holding.
        self.assertAlmostEqual(model.forecast(0., 50., 1), 50., places=4)

    def test_explicit_retry_keeps_the_existing_observation_and_energy(self):
        model = ActuatorResponseModel("humidity")
        model.set_regime(50)
        model.transition(1, 0, 48)
        model.sample(0, 48, 1, 100, True)
        model.sample(5, 48, 0, 0, True)
        model.transition(0, 5, 48)
        model.pilot.update(clean_retries=8, unsupported=True)
        history, samples = list(model.history), list(model.pilot["samples"])
        model.retry_unconfirmed()
        self.assertEqual(model.pilot["clean_retries"], 0)
        self.assertFalse(model.pilot["unsupported"])
        self.assertEqual(model.history, history)
        self.assertEqual(model.pilot["samples"], samples)
        self.assertEqual(model.pilot["off_time"], 5)
        self.assertEqual(model.gate(1, 0, 100)[0], 0)

    def test_apply_inside_model_regime_uses_current_target_for_correction(self):
        model = ActuatorResponseModel("humidity")
        model.set_regime(50)
        model.transition(1, 0, 48)
        model.transition(0, 5, 48)
        model.set_regime(55)
        model.latest_pv = 52
        self.assertEqual(model.regime_target, 50)
        self.assertEqual(model.gate(1, 0, 200)[0], 1)

    def test_opposite_apply_waits_for_old_response_to_settle_but_not_forever(self):
        model = ActuatorResponseModel("humidity")
        model.set_regime(50)
        model.transition(1, 0, 48)
        model.transition(0, 5, 48)
        model.pilot.update(clean_retries=8, unsupported=True)
        model.history = [(0., 5., 1, 1., model.generation)]
        physical_history = list(model.history)
        model.set_regime(45)
        model.latest_pv = 48
        model.pilot["samples"] = [(float(t), 48.) for t in range(140, 201)]
        self.assertEqual(model.gate(-1, 0, 100)[0], 0)
        self.assertEqual(model.gate(-1, 0, 200)[0], -1)
        self.assertIsNone(model.pilot)
        self.assertEqual(model.history, physical_history)
        model.transition(-1, 200, 48)
        self.assertEqual(model.pilot["direction"], -1)
        self.assertEqual(model.pilot["clean_retries"], 0)

    def test_weak_but_responsive_cooling_makes_finite_progress(self):
        controller, values, switches = self._unknown_plant("temperature", gain=.075)
        self.assertIn(-1, controller.response_model.fits)
        self.assertLess(max(values[-600:]), 20.5)
        self.assertGreater(len(switches), 2)

    def test_passive_drift_without_actuator_response_cannot_be_learned_as_gain(self):
        for kind in ("temperature", "humidity"):
            with self.subTest(kind=kind):
                controller, values, switches = self._unknown_plant(kind, gain=0., duration=2100)
                self.assertEqual(controller.response_model.fits, {})
                self.assertTrue(controller.diagnostics["warning"])
                # Limited retry doses may observe a transient obstruction; a
                # zero-response plant must never escalate into continuous ON.
                self.assertLessEqual(sum(direction != 0 for _, direction in switches), 10)
                self.assertEqual(controller.integral, 0.)

    def test_humidity_recovers_after_temperature_blocks_learning(self):
        controller, values, switches = self._unknown_plant("humidity", gain=.15, blocked_s=300)
        self.assertIn(1, controller.response_model.fits)
        self.assertLess(max(abs(v - 50.) for v in values[-600:]), 1.)
        self.assertGreater(sum(now > 300 and direction != 0 for now, direction in switches), 1)

    def test_humidity_above_target_can_request_drying_inside_old_two_point_band(self):
        c = SoftwarePairController("humidity")
        requests = [c.step(now=t, pv=51, target=50)["requested_direction"] for t in range(20)]
        self.assertIn(-1, requests)

    def test_raw_limit_prevents_opposite_prediction_enabling_unsafe_direction(self):
        c = SoftwarePairController("temperature")
        c.step(now=0, pv=75, target=70)
        d = c.step(now=1, pv=70.6, target=70)
        self.assertNotEqual(d["requested_direction"], 1)
        c = SoftwarePairController("temperature")
        c.step(now=0, pv=65, target=70)
        d = c.step(now=1, pv=69.4, target=70)
        self.assertNotEqual(d["requested_direction"], -1)

    def test_stale_gap_forces_off_and_requires_fresh_dwell(self):
        c = SoftwarePairController("temperature")
        c.step(now=0, pv=60, target=70)
        c.transition(1, 0)
        d = c.step(now=20, pv=61, target=70, active_direction=1, reported_output=100)
        self.assertEqual(d["requested_direction"], 0)
        self.assertTrue(d["force_stop"])
        c.transition(0, 20)
        self.assertEqual(c.step(now=21, pv=61, target=70)["requested_direction"], 0)

    def test_pulse_response_fit_and_flat_no_response_rejection(self):
        model = ActuatorResponseModel("humidity")
        for t in range(-20, 51):
            model.observe_environment(t, 25.)
        for direction in (-1, 1):
            pilot = dict(samples=[(float(t), 50 + .01*t + direction*.3*model._effect(t, 8, 12, 5))
                                  for t in range(51)], reported_power_s=5., power_samples=5,
                         direction=direction)
            fit = model._fit(pilot)
            self.assertIsNotNone(fit)
            self.assertAlmostEqual(fit["gain"], .3, delta=.06)
            self.assertAlmostEqual(fit["delay_s"], 8, delta=2)
            pilot["samples"] = [(float(t), 50 + .01*t) for t in range(51)]
            self.assertIsNone(model._fit(pilot))

    def test_irregular_sampling_preserves_regular_minimum_dwell(self):
        c = SoftwarePairController("temperature")
        active, now, changes = 0, 0., []
        for i in range(300):
            d = c.step(now=now, pv=69.8, target=70, active_direction=active,
                       reported_output=100 if active else 0)
            if d["requested_direction"] != active:
                if changes and not active:
                    self.assertGreaterEqual(now - changes[-1], 5)
                active = d["requested_direction"]
                c.transition(active, now)
                changes.append(now)
            now += (.8, 1.1, 1.8, 2.2)[i % 4]
        self.assertGreater(len(changes), 2)

    def test_apply_discards_out_of_regime_fit_but_retains_inflight_energy(self):
        for kind, old, new in (("temperature", 30., 70.), ("humidity", 50., 75.)):
            with self.subTest(kind=kind):
                c = SoftwarePairController(kind)
                c.step(now=0, pv=old, target=old)
                fit = dict(gain=.12, delay_s=6., tau_s=4., drift_per_s=-.001,
                           learned_target=old, samples=51, pulse_s=5., rmse=.02)
                generation = c.response_model.generation
                c.response_model.fits[1] = fit
                c.response_model.models[(generation, 1)] = fit
                c.response_model.history = [(0., 5., 1, 1., generation)]
                d = c.step(now=6, pv=old, target=new)
                self.assertEqual(c.response_model.fits, {})
                self.assertEqual(c.response_model.generation, generation + 1)
                self.assertGreater(c.response_model.pending_effect(6, retired_only=True), 0)
                self.assertIsNone(d["gain_estimate"])
                self.assertGreater(d["predicted_pv"], old)
                if kind == "temperature":
                    self.assertNotIn(1, c.response_model.unknown_directions)

    def test_integral_unwinds_above_target_while_heating_is_off(self):
        c = SoftwarePairController("temperature")
        c.step(now=0, pv=39.9, target=40)
        c.transition(1, 0)
        c.step(now=1, pv=39.9, target=40, active_direction=1, reported_output=100)
        c.transition(0, 5)
        c.integral = .2
        d = c.step(now=6, pv=40.1, target=40)
        self.assertTrue(d["learning"])
        self.assertEqual(d["gain_estimate_direction"], 1)
        self.assertLess(c.integral, .2)
        before = c.integral
        c.step(now=7, pv=39.9, target=40)
        self.assertGreater(c.integral, before)

    def test_minimum_dose_preflight_blocks_an_unsafe_one_second_quantum(self):
        c = SoftwarePairController("temperature")
        c.step(now=0, pv=30, target=30)
        c.response_model.fits[1] = dict(gain=.6, delay_s=6., tau_s=4., drift_per_s=0.)
        c.integral, c.credit = .6, 2.
        d = c.step(now=1, pv=30, target=30)
        self.assertEqual(d["requested_direction"], 0)
        self.assertEqual(d["decision"], "minimum_dose_wait")
        self.assertFalse(d["force_stop"])

    def test_forecast_can_stop_heat_before_old_five_second_hold(self):
        c = SoftwarePairController("temperature")
        c.step(now=0, pv=29.7, target=30)
        c.response_model.fits[1] = dict(gain=.2, delay_s=6., tau_s=4., drift_per_s=0.)
        c.integral=.6  # High-load operation retains the five-second minimum.
        c.transition(1, 0)
        c.step(now=1, pv=30, target=30, active_direction=1, reported_output=100)
        d = c.step(now=3, pv=30, target=30, active_direction=1, reported_output=100)
        self.assertEqual(d["requested_direction"], 0)
        self.assertFalse(d["force_stop"])
        d = c.step(now=5, pv=30, target=30, active_direction=1, reported_output=100)
        self.assertEqual(d["requested_direction"], 0)
        self.assertFalse(d["force_stop"])

    def test_output_block_warning_distinguishes_device_ceiling(self):
        for reason, phrase in (("device_ceiling", "hysteresis"), ("not_responding", "not responding")):
            c = SoftwarePairController("temperature")
            c.step(now=0, pv=65, target=70)
            c.transition(1, 0)
            for t in range(1, 8):
                d = c.step(now=t, pv=65, target=70, active_direction=1, reported_output=0,
                           output_block_reason=reason)
            self.assertIn(phrase, d["warning"])
            self.assertEqual(d["output_block_reason"], reason)
            self.assertFalse(d["learning"])

    def test_invalid_readings_and_clock_regression_rejected(self):
        for value in (float("nan"), float("inf"), True):
            with self.assertRaises(ValueError):
                SoftwarePairController("temperature").step(now=0, pv=value, target=70)
        c = SoftwarePairController("temperature")
        c.step(now=2, pv=69, target=70)
        with self.assertRaises(ValueError):
            c.step(now=1, pv=69, target=70)

    def test_data_gap_resets_trend_and_does_not_integrate_missing_time(self):
        c = SoftwarePairController("temperature")
        c.step(now=0, pv=69.0, target=70)
        c.step(now=1, pv=69.2, target=70)
        integral = c.integral
        d = c.step(now=200, pv=69.2, target=70)
        self.assertEqual(d["rate_per_s"], 0)
        self.assertEqual(d["integral"], integral)
        self.assertFalse(d["learning"])

    def test_direction_change_requires_an_off_transition(self):
        c = SoftwarePairController("temperature")
        c.step(now=0, pv=60, target=70)
        c.transition(1, 0)
        d = c.step(now=10, pv=80, target=70, active_direction=1, reported_output=100)
        self.assertEqual(d["requested_direction"], 0)

    def test_feedback_sensor_change_keeps_dwell_but_clears_old_derivative(self):
        c = SoftwarePairController("temperature")
        c.step(now=0, pv=65, target=70)
        c.step(now=1, pv=65.2, target=70)
        c.transition(1, 1)
        c.change_feedback_sensor()
        d = c.step(now=2, pv=70.1, target=70, active_direction=1, reported_output=100)
        self.assertEqual(d["rate_per_s"], 0)
        self.assertEqual(d["on_dwell_s"], 1)
        self.assertEqual(d["requested_direction"], 0)

    def test_sensor_switch_rebases_pending_measurements_not_physical_history(self):
        c = SoftwarePairController("humidity")
        c.step(now=0, pv=48, target=50)
        c.transition(1, 0)
        c.step(now=1, pv=48.1, target=50, active_direction=1, reported_output=100)
        c.step(now=2, pv=48.2, target=50, active_direction=1, reported_output=100)
        prior_samples = list(c.response_model.pilot["samples"])
        prior_history = list(c.response_model.history)
        c.change_feedback_sensor(-4.)
        self.assertEqual(c.response_model.history, prior_history)
        self.assertEqual(c.response_model.pilot["samples"], [(t, v - 4.) for t, v in prior_samples])
        self.assertEqual(c.response_model.pilot["start_pv"], 44.)
        self.assertEqual(c.last_transition, 0.)
        self.assertEqual(c.integral, 0.)

    def test_single_stops_on_measured_target_despite_dwell(self):
        c = SoftwarePairController("temperature")
        c.step(now=0, pv=68, target=70, mode="single")
        c.transition(1, 0)
        d = c.step(now=1, pv=70, target=70, active_direction=1, mode="single")
        self.assertEqual(d["requested_direction"], 0)
        self.assertTrue(d["force_stop"])

    def test_bounded_delayed_synthetic_plant_does_not_run_away_or_chatter(self):
        # This test checks boundedness/dwell on one illustrative model. It is
        # deliberately not a claim about the real machine's final error band.
        c = SoftwarePairController("temperature")
        pv, heat, active = 70., .7, 0
        delay = [.7] * 6
        values, transitions = [], []
        for now in range(900):
            d = c.step(now=now, pv=pv, target=70, active_direction=active,
                       reported_output=100 if active else 0)
            if d["requested_direction"] != active:
                active = d["requested_direction"]
                c.transition(active, now)
                transitions.append((now, d["force_stop"],active))
            delay.append(max(0, active))
            heat += (delay.pop(0) - heat) / 7.
            pv += -.0958 - .0153 * (pv - 70) + .1371 * heat - (.12 if active < 0 else 0)
            values.append(pv)
            self.assertLessEqual(abs(d["demand"]), 1)
            self.assertLessEqual(abs(d["integral"]), 1.)
        self.assertGreater(min(values[-300:]), 68)
        self.assertLess(max(values[-300:]), 71)
        for before, after in zip(transitions, transitions[1:]):
            if before[2]==0:
                self.assertGreaterEqual(after[0] - before[0], 5)


if __name__ == "__main__":
    unittest.main()
