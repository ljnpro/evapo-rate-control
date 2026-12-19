"""Detached R51 policy tests with declared synthetic observations; no hardware."""
from pathlib import Path
import copy
import hashlib
import importlib.util
import json
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
PATH = Path(__file__).resolve().parent / 'candidate/control.py'
def module(path,name):
    spec=importlib.util.spec_from_file_location(name,path)
    value=importlib.util.module_from_spec(spec);sys.modules[name]=value;spec.loader.exec_module(value)
    return value
M=module(PATH,'_mist_far_ramp_candidate')
BASE=module(Path(__file__).resolve().parent/'control-before-C5.py','_mist_far_ramp_baseline')
sys.path.insert(0,str(ROOT/'app'))
from control_update import migrate_controller


class FarRamp(unittest.TestCase):
    def make(self,now=1000.,pv=35.,rise=0.,span=90.,rung=0,base=M):
        c=base.SoftwarePairController('humidity');c.target=50.;c.last_time=now-1.;c.last_pv=pv
        c.last_transition=now-100.;c.mist_host_quantum_s=.25;c.mist_host_startup_grace_s=15.
        c.mist_host_timed_capability=dict(version='mist-bounded-v1',max_s=10.,observe_s=.1,
            onset_reserve_s=.5,off_reserve_s=1.)
        c.mist_native_wetting_s=0.
        c.mist_native_thermal_startup_ready=True
        c.mist_native_thermal_startup_policy=M.NATIVE_THERMAL_STARTUP_POLICY
        c.mist_native_thermal_startup_scope=('session','run',0,0,'profile',55.)
        m=c.response_model
        for t in range(int(now-400),int(now)+1):m.observe_environment(float(t),55.)
        count=int(span/2.5)
        samples=[(now-span+i*2.5,pv-rise+rise*i/count,55.) for i in range(count+1)]
        s=dict(samples=samples,requests=[],permissions=7,actual_s=2.,rung=rung,engaged=True,
            context=(55.,.25,15.),window_at=now-span,backoff_until=0.,status='indicated_tracking',
            target=50.,mode='hold',generation=m.generation,engagement_origin='native_thermal_startup',
            startup_scope=c.mist_native_thermal_startup_scope)
        m.mist_indicated_feedback=s;m.external_pending_upper=2880.
        m.history=[(now-70.,now-69.6,1,1.,m.generation),(now-60.,now-59.6,1,1.,m.generation)]
        m.last_observation=(now-1.,0,0.,m.generation)
        m.mist_request_execution_records=[dict(complete=True,planned_s=.25,mode='SHORT',context=(.25,15.),
            completion_provenance='verified_SHORT_deadline_receipt',first_positive_at=now-70.,
            off_at=now-69.6,observed_positive_s=.4)]
        c.diagnostics['feedback_basis']='pair_mean'
        return c,s

    @staticmethod
    def choose(c,now=1000.,pv=35.):
        return c._mist_indicated_feedback_dose(now,pv,50.,False,warranted=True,allowed=False,mode='hold')

    def test_far_stall_can_review_after_ninety_seconds_not_before(self):
        c,s=self.make(span=87.5)
        self.assertFalse(c._mist_indicated_far_ramp(1000.,35.,50.,s));self.assertEqual(s['rung'],0)
        c,s=self.make()
        before=copy.deepcopy((c.response_model.history,c.response_model.fits,c.response_model.external_pending_upper,s['requests']))
        self.assertEqual(self.choose(c),.25)
        self.assertEqual(s['rung'],1)
        self.assertEqual((c.response_model.history,c.response_model.fits,c.response_model.external_pending_upper,s['requests']),before)
        self.assertEqual(s['permissions'],7)

    def test_current_healthy_two_point_four_seven_rh_rise_does_not_promote(self):
        # The user's reported first30-vs-last30 difference is2.47RH over90s.
        # A linear3.705RH total rise has exactly that block difference.
        c,s=self.make(pv=38.,rise=3.705)
        self.assertFalse(c._mist_indicated_far_ramp(1000.,38.,50.,s))
        self.assertEqual(s['rung'],0)

    def test_rate_threshold_is_scaled_to_actual_endpoint_separation(self):
        # 1.5RH endpoint difference over60s is healthy relative to the original
        # 3RH/150s requirement; shortening the review cannot relabel it weak.
        c,s=self.make(rise=2.25)
        self.assertFalse(c._mist_indicated_far_ramp(1000.,35.,50.,s))
        c,s=self.make(rise=.6)
        self.assertTrue(c._mist_indicated_far_ramp(1000.,35.,50.,s))

    def test_only_genuine_stable_fresh_far_window_is_eligible(self):
        changes=(lambda c,s:s['samples'].__setitem__(10,(935.,46.,55.)),
                 lambda c,s:s['samples'].__setitem__(10,(935.,35.,56.6)),
                 lambda c,s:s.update(samples=s['samples'][::3]),
                 lambda c,s:s.update(samples=s['samples'][:-3]),
                 lambda c,s:s.update(engaged=False))
        for change in changes:
            with self.subTest(change=change):
                c,s=self.make();change(c,s)
                self.assertFalse(c._mist_indicated_far_ramp(1000.,35.,50.,s));self.assertEqual(s['rung'],0)

    def test_intent_or_recent_unmatured_power_cannot_promote(self):
        for kind in ('no_actual','no_complete','unconfirmed','too_recent'):
            with self.subTest(kind=kind):
                c,s=self.make();m=c.response_model
                if kind=='no_actual':m.history=[]
                elif kind=='no_complete':m.mist_request_execution_records=[]
                elif kind=='unconfirmed':m.mist_request_execution_records[0]['complete']=False
                else:m.mist_request_execution_records[0].update(first_positive_at=980.,off_at=981.)
                self.assertFalse(c._mist_indicated_far_ramp(1000.,35.,50.,s));self.assertEqual(s['rung'],0)

    def test_ninety_second_step_floor_and_original_review_cannot_double_promote(self):
        c,s=self.make(span=180.)
        s['far_ramp_window_at']=910.;s['far_ramp_last_step_at']=950.
        self.choose(c);self.assertEqual(s['rung'],0)
        c,s=self.make(span=180.)
        s['far_ramp_window_at']=910.
        self.choose(c)
        # The fast review promotes once; the old180s block sees the same step
        # stamp and must not add its previous two-rung flat-response increase.
        self.assertEqual(s['rung'],1)
        self.assertEqual(s['far_ramp_last_step_at'],1000.)

    def test_near_target_keeps_original_long_review(self):
        c,s=self.make(pv=46.,span=90.)
        self.choose(c,pv=46.);self.assertEqual(s['rung'],0)
        self.assertEqual(s['window_at'],910.)

    def test_raw_and_forecast_brakes_withhold_new_permission(self):
        c,s=self.make(pv=49.6)
        self.assertEqual(self.choose(c,pv=49.6),0.)
        self.assertEqual(s['permissions'],7)
        c,s=self.make(pv=47.)
        c.response_model.motion_samples=[(970.+i,45.8+.04*i) for i in range(31)]
        self.assertEqual(self.choose(c,pv=47.),0.)
        self.assertEqual(s['permissions'],7)

    def test_native_wetting_limit_and_thermal_revocation_still_block(self):
        c,s=self.make();c.mist_native_wetting_s=900.
        self.assertEqual(self.choose(c),0.);self.assertEqual(s['permissions'],7)
        self.assertLessEqual(s['wetting_limit_s'],180.)
        c,s=self.make();c.mist_native_thermal_startup_ready=False
        self.assertIsNone(self.choose(c));self.assertFalse(s['engaged'])
        self.assertEqual(c.response_model.external_pending_upper,2880.)

    def test_hot_migration_preserves_original_clocks_and_retained_physical_state(self):
        c,s=self.make(base=BASE)
        before=copy.deepcopy((c.last_transition,c.response_model.history,c.response_model.external_pending_upper,
                              c.response_model.mist_indicated_feedback))
        migrated=migrate_controller(c,M)
        self.assertEqual((migrated.last_transition,migrated.response_model.history,migrated.response_model.external_pending_upper,
                          migrated.response_model.mist_indicated_feedback),before)
        self.assertEqual(self.choose(migrated),.25)
        self.assertEqual(migrated.last_transition,before[0])
        self.assertEqual(migrated.response_model.mist_indicated_feedback['rung'],1)


if __name__=='__main__':
    suite=unittest.defaultTestLoader.loadTestsFromTestCase(FarRamp)
    result=unittest.TextTestRunner(verbosity=2).run(suite)
    Path(__file__).with_name('candidate-test-result.json').write_text(json.dumps(dict(
        candidate=str(PATH),sha256=hashlib.sha256(PATH.read_bytes()).hexdigest().upper(),version=M.ALGORITHM_VERSION,
        tests_run=result.testsRun,failures=len(result.failures),errors=len(result.errors),passed=result.wasSuccessful()),indent=2)+'\n')
    raise SystemExit(not result.wasSuccessful())
