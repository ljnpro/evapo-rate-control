"""Synthetic coverage/price counterexamples; no model qualification grants."""
from pathlib import Path
import sys
import types
import unittest
P=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(P/'app'),str(P/'dependencies')]
from native_ledger import NativeLedger
from native_input_partition import NativeInputPartition
from test_host_candidate import channels


class InputPartitionTests(unittest.TestCase):
    def ledger(self,source='backup:generic'):
        l=NativeLedger('session');l.observe(channels(),0.);l.adopt_native_history_bound(0.,0.)
        r=l.issue(4,0.,source=source,nominal_s=.25,exposure_upper_s=.5)
        l.claim_dispatch(r);on=channels();on[3].update(output_disabled=False,output=100.)
        l.observe(on,0.);l.observe(channels(),.4)
        return l,r
    def facade(self,l,*,coverage=((0.,.4,1.),),gain=8.,reviewed=False):
        return types.SimpleNamespace(reviewed_policy_active=reviewed,
            represented_positive_intervals=lambda now:coverage,
            represented_pending_upper=lambda now,intervals,possible=False:
                tuple(gain*p*l._arrival_remainder(a,b,now) for a,b,p in intervals))

    def test_covered_generic8_input_keeps_original_native16_price_once(self):
        l,r=self.ledger();facade=self.facade(l)
        result=NativeInputPartition(l).snapshot(.4,facade)
        self.assertAlmostEqual(result['external_pending_upper'],3.2)
        self.assertAlmostEqual(result['external_pending_upper']+8.*.4,16.*.4)
        self.assertIsNone(result['unrepresented_positive_span'])
        self.assertEqual(l.issue_actual[r.permission_id],.4)

    def test_missing_actual_cost_and_proof_span_cannot_be_paid_by_other_water(self):
        l,r=self.ledger('primary:reviewed-primary-policy')
        facade=self.facade(l,coverage=((.1,.3,.5),),reviewed=True)
        result=NativeInputPartition(l).snapshot(.4,facade)
        self.assertAlmostEqual(result['external_pending_upper'],16.*.3)
        self.assertEqual(result['unrepresented_positive_span'],(0.,.4))
        # Dirty/no brain loses private coverage, not native history/costs.
        self.assertAlmostEqual(NativeInputPartition(l).snapshot(.4)['external_pending_upper'],6.4)

    def test_healthy_reviewed_coverage_keeps_original_price_without_generic_repricing(self):
        l,r=self.ledger('primary:reviewed-primary-policy')
        result=NativeInputPartition(l).snapshot(.4,self.facade(l,gain=0.,reviewed=True))
        self.assertEqual(result['external_pending_upper'],0.)
        self.assertIsNone(result['unrepresented_positive_span'])
        # The independent native fallback ledger STILL retains16.
        self.assertAlmostEqual(l.pending_positive_upper(.4),6.4)

    def test_known_net_shared_pool_no_additive_credit_and_pruned_tail_not_zero(self):
        l,r=self.ledger()
        self.assertAlmostEqual(NativeInputPartition(l).snapshot(.4,self.facade(l,gain=0.))['external_pending_upper'],6.4)
        before=NativeInputPartition(l).snapshot(1000.)['external_pending_upper']
        l.observe(channels(),1000.)
        after=NativeInputPartition(l).snapshot(1000.)['external_pending_upper']
        self.assertAlmostEqual(before,after);self.assertGreater(after,0.)
        self.assertEqual(l.actual_positive_s[3],.4)

    def test_real_current_primary_additive_complement_charged_exactly_once(self):
        import control
        from control_bridge import D27BPrimaryFacade
        from native_bundle import BUNDLED_PRIMARY_SHA256
        l,r=self.ledger()
        facade=D27BPrimaryFacade('humidity',control,BUNDLED_PRIMARY_SHA256,
            facts_provider=lambda:None,request_provider=lambda:())
        facade.port.actual_observer.reviewed_primary=False
        model=facade.source_controller.response_model
        # Synthetic native observed exposure already present in the pure
        # actual ledger. This grants no gain/NET/proof/response evidence.
        model.history=[(0.,.4,1,1.,model.generation)]
        before=tuple(model.history)
        result=NativeInputPartition(l).snapshot(.4,facade)
        self.assertAlmostEqual(result['external_pending_upper'],3.2)
        facade.set_native_context(mode='hold',output_block_reason=None,identification_allowed=False,
            external_pending_upper=result['external_pending_upper'],
            unrepresented_positive_span=result['unrepresented_positive_span'])
        self.assertAlmostEqual(model.mist_upper_pending(.4),l.pending_positive_upper(.4))
        self.assertEqual(tuple(model.history),before)
        self.assertEqual(l.issue_actual[r.permission_id],.4)
        self.assertFalse(model.mist_prediction_confident(model.fits.get(1)))

    def test_real_current_held_coverage_does_not_hide_missing_long_gap(self):
        import control
        from control_bridge import D27BPrimaryFacade
        from native_bundle import BUNDLED_PRIMARY_SHA256
        l,r=self.ledger('primary:reviewed-primary-policy')
        f=D27BPrimaryFacade('humidity',control,BUNDLED_PRIMARY_SHA256,
            facts_provider=lambda:None,request_provider=lambda:())
        m=f.source_controller.response_model;m.last_observation=(0.,1,1.,m.generation)
        f.set_native_context(mode='hold',output_block_reason=None,identification_allowed=False,evaluation_at=.3)
        result=NativeInputPartition(l).snapshot(.4,f)
        self.assertEqual(result['external_pending_upper'],0.)
        self.assertIsNone(result['unrepresented_positive_span'])
        self.assertEqual(m.history,[])
        # Past the real <=10s bookkeeping limit there is no invented bridge.
        m.last_observation=(-20.,1,1.,m.generation)
        result=NativeInputPartition(l).snapshot(.4,f)
        self.assertAlmostEqual(result['external_pending_upper'],6.4)
        self.assertEqual(result['unrepresented_positive_span'],(0.,.4))

    def test_native_request_preserves_real_timed_startup_window_data(self):
        from mist_host import MistHost
        from mist_deadline import Readback
        from native_pair_runtime import NativePairRuntime
        l,r=self.ledger();app=types.SimpleNamespace(_native_ledger=l)
        app._mist=MistHost(app)
        token=app._mist.deadline.enable_attempt(1.,1.2,mode='TIMED_LONG')
        app._mist._timing_request={'native_permission_id':r.permission_id}
        app._mist.deadline.observe(token,Readback(1.9,False,0.))
        app._mist.deadline.observe(token,Readback(2.1,False,100.))
        owner=NativePairRuntime.__new__(NativePairRuntime);owner.app=app
        owner.pair=types.SimpleNamespace(high_channel=3,low_channel=4)
        before=dict(app._mist.deadline.dose)
        request=owner.actual_requests()[0]
        self.assertAlmostEqual(request['startup_window_s'],.2)
        self.assertEqual(app._mist.deadline.dose,before)
        self.assertIsNone(app._mist.native_startup_window('another-permission'))

if __name__=='__main__':unittest.main(verbosity=2)
