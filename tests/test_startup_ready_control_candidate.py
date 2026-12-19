"""Offline candidate policy checks; no device/controller or native app is opened."""
from pathlib import Path
import copy
import importlib.util
import math
import sys
import unittest

ROOT=Path(__file__).resolve().parents[1]
PATH=ROOT/'analysis/humidity-startup-ready-20261105/candidate/control.py'
SPEC=importlib.util.spec_from_file_location('_startup_ready_control_candidate',PATH)
CONTROL=importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name]=CONTROL
SPEC.loader.exec_module(CONTROL)
sys.path.insert(0,str(ROOT/'app'))
from control_update import migrate_controller


class NativeThermalStartupControlTests(unittest.TestCase):
    def humidity(self,*,ready=True,pv=35.):
        c=CONTROL.SoftwarePairController('humidity')
        c.mist_host_quantum_s=.25
        c.mist_host_startup_grace_s=15.
        c.mist_host_timed_capability=dict(version='mist-bounded-v1',max_s=10.,
            observe_s=.1,onset_reserve_s=.5,off_reserve_s=1.)
        c.response_model.external_pending_upper=2880.
        c.response_model.observe_environment(0.,20.)
        c.step(now=0.,pv=pv,target=55.,identification_allowed=False)
        c.diagnostics['feedback_basis']='pair_mean'
        # The old warmup remains in the full nuisance-fit history. The native
        # owner attests the subsequent sixty seconds of both raw T channels.
        for t in range(1,61):
            c.response_model.observe_environment(float(t),45.)
            c.observe_idle(float(t),pv,False)
        c.response_model.observe_environment(61.,45.)
        c.mist_native_wetting_s=0.
        c.mist_native_thermal_startup_ready=ready
        c.mist_native_thermal_startup_policy=CONTROL.NATIVE_THERMAL_STARTUP_POLICY
        c.mist_native_thermal_startup_scope=('session','run',0,0,'profile',45.)
        return c

    def test_ready_enters_bounded_existing_role_without_forging_prediction_or_refunding_pending(self):
        c=self.humidity();m=c.response_model
        self.assertFalse(m.compensation_ready(61.))
        before=(copy.deepcopy(m.fits),copy.deepcopy(m.models),m.generation,
            m.external_pending_upper,copy.deepcopy(m.history))
        d=c.step(now=61.,pv=35.,target=55.,identification_allowed=False)
        self.assertEqual(d['requested_direction'],1)
        self.assertEqual(d['min_on_s'],.25)
        self.assertEqual(c.mist_requested_execution_mode,'SHORT')
        admission=c.indicated_feedback_admission(61.,35.,55.)
        self.assertEqual(admission['role'],'INDICATED_FEEDBACK_ENGINEERING_V1')
        self.assertGreaterEqual(admission['exposure'],.75)
        self.assertEqual((m.fits,m.models,m.generation,m.external_pending_upper),before[:4])
        self.assertEqual([r for r in m.history if r[2]==1 and r[3]>0.],[])
        self.assertFalse(d['effective_identification_allowed'])
        self.assertFalse(m.last_feedback_observation[1])
        self.assertIsNone(d['response_model'])
        self.assertEqual(m.mist_indicated_feedback['rung'],0)
        self.assertEqual(m.mist_indicated_feedback['permissions'],1)

    def test_missing_or_unbound_readiness_cannot_bootstrap_from_zero_power(self):
        for change in ({'mist_native_thermal_startup_ready':False},
                {'mist_native_thermal_startup_ready':1},
                {'mist_native_thermal_startup_policy':'other'},
                {'mist_native_thermal_startup_scope':None}):
            with self.subTest(change=change):
                c=self.humidity();c.__dict__.update(change)
                d=c.step(now=61.,pv=35.,target=55.,identification_allowed=False)
                self.assertEqual(d['requested_direction'],0)
                self.assertEqual(c.response_model.external_pending_upper,2880.)
                self.assertFalse(c.response_model.mist_indicated_feedback['engaged'])

    def test_full_native_wetting_quota_still_withholds_first_startup_quantum(self):
        c=self.humidity();c.mist_native_wetting_s=900.
        d=c.step(now=61.,pv=35.,target=55.,identification_allowed=False)
        self.assertEqual(d['requested_direction'],0)
        self.assertEqual(c.response_model.mist_indicated_feedback['permissions'],0)
        self.assertEqual(c.response_model.external_pending_upper,2880.)

    def test_raw_goal_brake_and_missing_deadline_capability_still_block(self):
        c=self.humidity(pv=54.6)
        self.assertEqual(c.step(now=61.,pv=54.6,target=55.,identification_allowed=False)['requested_direction'],0)
        c=self.humidity();c.mist_host_timed_capability=None
        self.assertEqual(c.step(now=61.,pv=35.,target=55.,identification_allowed=False)['requested_direction'],0)

    def test_revocation_preserves_reserved_requests_pending_and_physical_deadline_identity(self):
        c=self.humidity();c.step(now=61.,pv=35.,target=55.,identification_allowed=False)
        c.transition(1,61.,reported_output=100.)
        active=(c.last_transition,c.mist_active_dose_s,c.mist_active_execution_mode)
        requests=copy.deepcopy(c.response_model.mist_indicated_feedback['requests'])
        c.mist_native_thermal_startup_ready=False
        c.response_model.observe_environment(62.,45.)
        c.step(now=62.,pv=35.,target=55.,active_direction=1,reported_output=100.,identification_allowed=False)
        self.assertEqual((c.last_transition,c.mist_active_dose_s,c.mist_active_execution_mode),active)
        self.assertEqual(c.response_model.external_pending_upper,2880.)
        after=c.response_model.mist_indicated_feedback['requests']
        self.assertEqual(len(after),len(requests))
        for key in ('reserved_at','dose_s','exposure','enabled_at'):
            self.assertEqual(after[0][key],requests[0][key])
        self.assertFalse(c.response_model.mist_indicated_feedback['engaged'])


class FeedbackTimingControlTests(unittest.TestCase):
    def heater(self):
        c=CONTROL.SoftwarePairController('temperature')
        c.step(now=0.,pv=44.5,target=45.)
        c.response_model.motion_samples=[(float(t),44.5) for t in range(75,105)]
        c.last_time=104.;c.last_pv=44.5;c.slope=0.;c.credit=3.
        c.last_transition=100.;c.last_power_direction=1;c.prior_direction=1
        c.response_seen=True
        c.response_model.history=[(70.,75.,1,1.,0)]
        return c

    def test_heating_default_ten_uses_original_off_age_and_has_no_periodic_restart(self):
        c=self.heater()
        for t in range(105,110):
            d=c.step(now=float(t),pv=44.5,target=45.)
            self.assertEqual(d['requested_direction'],0)
            self.assertEqual(d['min_off_s'],10.)
            self.assertEqual(c.last_transition,100.)
        d=c.step(now=110.,pv=44.5,target=45.)
        self.assertEqual(d['requested_direction'],1)
        self.assertEqual(c.last_transition,100.)
        c=self.heater();c.integral=-1.;c.credit=-10.
        self.assertEqual(c.step(now=110.,pv=45.,target=45.)['requested_direction'],0)

    def test_runtime_increase_and_decrease_do_not_restart_off_timer_or_rewrite_history(self):
        c=self.heater();original=c.response_model.history[0]
        for t in range(105,110):c.step(now=float(t),pv=44.5,target=45.)
        c.heating_steady_off_s=20.
        for t in range(110,115):
            self.assertEqual(c.step(now=float(t),pv=44.5,target=45.)['requested_direction'],0)
            self.assertEqual(c.last_transition,100.)
        c.heating_steady_off_s=7.
        d=c.step(now=115.,pv=44.5,target=45.)
        self.assertEqual(d['requested_direction'],1)
        self.assertEqual(c.last_transition,100.)
        self.assertEqual(c.response_model.history[0],original)

    def test_warmup_motion_and_single_mode_keep_existing_five_second_floor(self):
        for pv,mode,slope in ((42.,'hold',0.),(44.5,'single',0.),(44.5,'hold',.1)):
            c=self.heater();c.slope=slope;c.last_pv=pv
            d=c.step(now=105.,pv=pv,target=45.,mode=mode)
            self.assertEqual(d['min_off_s'],5.)

    def test_config_caps_defaults_and_floors(self):
        for field,kind,direction,default,lo,hi in (
                ('heating_steady_off_s','temperature',1,10.,5.,60.),
                ('humidifying_off_s','humidity',1,5.,5.,120.),
                ('drying_off_s','humidity',-1,10.,10.,300.)):
            c=CONTROL.SoftwarePairController(kind);c.heating_steady_hold=True
            for value in (lo,hi):
                setattr(c,field,value);self.assertEqual(c.minimum_off_s(direction),value)
            for value in (True,math.nan,math.inf,lo-1.,hi+1.,'20'):
                setattr(c,field,value);self.assertEqual(c.minimum_off_s(direction),default)

    def test_hot_migration_and_target_reset_preserve_settings_and_original_dwell(self):
        c=self.heater();c.heating_steady_off_s=23.;c.humidifying_off_s=17.;c.drying_off_s=31.
        c.mist_native_thermal_startup_ready=True
        c.mist_native_thermal_startup_policy=CONTROL.NATIVE_THERMAL_STARTUP_POLICY
        c.mist_native_thermal_startup_scope=('session','run',0,0,'profile',45.)
        before=(c.last_transition,copy.deepcopy(c.response_model.history))
        c=migrate_controller(c,CONTROL)
        c.reset(preserve_response=True)
        self.assertEqual((c.heating_steady_off_s,c.humidifying_off_s,c.drying_off_s),(23.,17.,31.))
        self.assertEqual((c.last_transition,c.response_model.history),before)
        self.assertTrue(c._mist_native_thermal_startup())


if __name__=='__main__':unittest.main(verbosity=2)
