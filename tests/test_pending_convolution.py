"""Native bound mathematics on synthetic reported input; no gain inference."""
from pathlib import Path
import math
import sys
import unittest
P=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(P/'app'),str(P/'dependencies')]
from native_ledger import NativeLedger
from test_host_candidate import channels


class PendingConvolutionTests(unittest.TestCase):
    def test_short_delay_tail_and_exact_input_end_survive_pruning(self):
        l=NativeLedger('session');l.observe(channels(),0.);l.adopt_native_history_bound(0.,0.)
        r=l.issue(4,0.,source='synthetic16',nominal_s=.25,exposure_upper_s=.5)
        l.claim_dispatch(r);on=channels();on[3].update(output_disabled=False,output=100.)
        l.observe(on,0.);l.observe(channels(),.4)
        self.assertAlmostEqual(l.pending_positive_upper(.4),6.4)
        before=l.pending_positive_upper(1000.)
        self.assertGreater(before,0.)
        l.observe(channels(),1000.)
        self.assertAlmostEqual(l.pending_positive_upper(1000.),before)
        self.assertEqual(l.actual_positive_s[3],.4)
        self.assertEqual(l.issue_actual[r.permission_id],.4)
        self.assertTrue(all(b>100. for a,b,p,g,key,kind in l.pending_segments))

    def test_continuous_normal_retains_only_future_arrival_not_lifetime_energy(self):
        l=NativeLedger('session');l.observe(channels(),0.);l.adopt_native_history_bound(0.,0.)
        r=l.issue(4,0.,source='primary:reviewed-primary-policy',nominal_s=10.,exposure_upper_s=None)
        l.claim_dispatch(r);on=channels();on[3].update(output_disabled=False,output=100.)
        for t in range(0,3601,3):l.observe(on,float(t))
        l.observe(channels(),3601.)
        self.assertEqual(l.actual_positive_s[3],3601.)
        pending=l.pending_positive_upper(3601.)
        self.assertGreater(pending,2879.);self.assertLessEqual(pending,2880.000001)
        self.assertLess(pending,16.*l.issue_actual[r.permission_id]/10.)
        self.assertLess(len(l.pending_segments),5)
        self.assertGreater(l.pending_positive_upper(5000.),0.)

    def test_actual_timing_excess_keeps_immutable16_price(self):
        l=NativeLedger('session');l.observe(channels(),0.);l.adopt_native_history_bound(0.,0.)
        r=l.issue(4,0.,source='synthetic_independent_certificate',nominal_s=.25,
            exposure_upper_s=.3,gain_upper=2.)
        l.claim_dispatch(r);on=channels();on[3].update(output_disabled=False,output=100.)
        l.observe(on,0.);l.observe(channels(),.5)
        self.assertAlmostEqual(l.pending_positive_upper(.5),2.*.3+16.*.2)
        self.assertEqual(l.issue_actual[r.permission_id],.5)

if __name__=='__main__':unittest.main(verbosity=2)
