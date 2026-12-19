"""Finite unknown-history coast and explicit runtime lifecycle, no device I/O."""
from dataclasses import replace
from pathlib import Path
import math
import sys
import types
import unittest
import tempfile
import time
import threading
P=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(P/'app'),str(P/'dependencies')]
from native_startup import NativeStartupHistory
from native_ledger import NativeLedger,NativeSafetyError
from backup_control import Facts
from test_host_candidate import channels


class StartupHistoryTests(unittest.TestCase):
    def app(self):
        l=NativeLedger('declared-session');l.observe(channels(),0.)
        app=types.SimpleNamespace(_native_ledger=l,channels=channels(),
            run={'id':'run','target_revision':0,'hardware_profile':{'synthetic_committed':True,
                'retained_setpoints':[c['sp'] for c in channels()]}},
            supervisor=types.SimpleNamespace(_temperature_gate={'allowed':True},armed=True,fault=None,
                operating_setpoints=tuple(c['sp'] for c in channels()),
                pairs=[types.SimpleNamespace(target=30.)]),stop_intent_revision=0,
            control_owned=True,emergency=threading.Event(),pending_stops=0,_stopping=0)
        app._native_context_snapshot=lambda c,t:object()
        app.requests=[];app.request_native_context_refresh=app.requests.append
        return app,NativeStartupHistory(app)

    def test_unknown_never_zero_finitely_coasts_with_real_settled_frames(self):
        app,s=self.app();s.begin_run('run',0.)
        self.assertEqual(s.upper,2880.);self.assertFalse(s.retired)
        self.assertTrue(1014.<s.metadata(0.)['default_seconds_to_point1']<1015.)
        # Feed actual in-memory OFF readback; time alone cannot retire.
        self.assertLess(s.remaining(1100.),.1);self.assertFalse(s.retired)
        # Ordinary indicated readiness independently needs both real T probes
        # within their target band for sixty continuous seconds.
        for t in range(1030,1101):
            app._native_ledger.observe(channels(),float(t));s.observe(float(t))
        self.assertTrue(s.retired);self.assertGreater(s.remaining(1100.),0.)
        f=Facts('declared-session',1,1100.,1100.,0,0,40.,90.,30.)
        self.assertFalse(s.pre_evaluation_wait(f,reserve_s=1.5))
        self.assertEqual(app._native_ledger.actual_positive_s,[0.]*4)

    def test_continuous_thermal_hold_does_not_need_optional_token_or_grant_it(self):
        app,s=self.app();s.begin_run('run',0.)
        app._native_context_snapshot=lambda *a:None
        on=channels();on[1].update(output_disabled=False,output=100.)
        for t in range(1060,1101):
            app._native_ledger.observe(on,float(t));s.observe(float(t))
        self.assertTrue(s.retired);self.assertGreater(s.remaining(1100.),0.)
        self.assertEqual(app.requests,[])
        self.assertIsNone(app._native_context_snapshot())
        # Reconfiguration revokes retirement, without rebasing/zeroing water.
        anchor=s.anchor;app.run['hardware_profile']={'different_committed':True}
        app._native_ledger.observe(on,1101.);s.observe(1101.)
        self.assertFalse(s.retired);self.assertEqual(s.anchor,anchor)
        app,s=self.app();s.begin_run('run',0.);app.supervisor.armed=False
        for t in range(1060,1101):
            app._native_ledger.observe(channels(),float(t));s.observe(float(t))
        self.assertFalse(s.retired)

    def test_start_hot_target_changes_do_not_erase_bound_or_stop_costs(self):
        app,s=self.app();s.begin_run('run',0.);old=(s.anchor,s.upper)
        app.run['target_revision']=2;s.begin_run('run',100.)
        self.assertEqual((s.anchor,s.upper),old)
        app._native_ledger.observe(channels(),200.);s.begin_run('new-run',200.)
        self.assertEqual(s.kind,'RETAINED_NATIVE_ACTUAL_PENDING_SNAPSHOT')
        self.assertGreater(s.upper,0.);self.assertEqual(len(app._native_ledger.issues),0)
        self.assertEqual(app._native_ledger.inherited_at,0.)

    def test_positive_humidity_only_and_unknown_old_handle_does_not_invent_off(self):
        app,s=self.app();s.begin_run('run',0.)
        f=Facts('declared-session',1,0.,0.,0,0,40.,90.,30.)
        self.assertTrue(s.pre_evaluation_wait(f,reserve_s=1.5))
        self.assertFalse(s.pre_evaluation_wait(replace(f,target=35.),reserve_s=1.5))
        l=app._native_ledger
        r=l.issue(4,1.,source='fixture',nominal_s=.25,exposure_upper_s=.5)
        l.claim_dispatch(r);l.invalidate_continuity('new-handle');l.observe(channels(),2.)
        with self.assertRaises(NativeSafetyError):s.begin_run('new-run',2.)
        self.assertEqual(len(l.issues),1)

    def test_real_default_start_stop_start_and_new_handle_own_distinct_runtime(self):
        sys.path.insert(0,str(P.parents[2]/'app/vendor'))
        from server import Dashboard,SimulationController
        class MemoryDevice(SimulationController):
            def read_parameters(self):
                x=super().read_parameters();self.last_parameters_received_at=time.monotonic();return x
            def read_snapshot(self):
                x=super().read_snapshot();self.last_snapshot_received_at=time.monotonic()
                observer=getattr(self,'native_readback_observer',None)
                if callable(observer):observer(x,self.last_snapshot_received_at)
                return x
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as d:
            a=Dashboard(Path(d)/'runs',factory=lambda *args,**kw:MemoryDevice())
            intent=dict(setpoints=[21.3,21.3,None,None],control_mode='hold',control_engine='software')
            connection=dict(mode='serial',port='COM99',baudrate=9600,address=1)
            try:
                a.connect_and_stop(connection);a.start(intent)
                owners=tuple(a._native_engines.values());session=a._native_ledger.session_id
                owners[0].runtime.unhealed_faults=1
                ledger=a._native_ledger;anchor=ledger.inherited_at
                self.assertEqual(len(owners),2)
                # The real facade/runtime ALL-pair coordinator replaces the
                # actual primary and recovery source, not just pair.control.
                import control
                from native_bundle import BUNDLED_PRIMARY_SHA256
                from native_source_update import stage_all_sources,validate_all_sources,commit_all_sources
                old_brains=tuple(o.facade.source_controller for o in owners)
                old_brains[0].integral=.3
                old_ledger=(tuple(ledger.actual_positive_s),len(ledger.issues),ledger.inherited_at)
                stages=stage_all_sources(a,control,BUNDLED_PRIMARY_SHA256)
                validate_all_sources(a,stages)
                with a.write_gate,a.lock:receipts=commit_all_sources(a,stages)
                self.assertEqual(len(receipts),2)
                for i,o in enumerate(owners):
                    self.assertIsNot(o.facade.source_controller,old_brains[i])
                    self.assertIs(o.runtime.primary.controller,o.facade.source_controller)
                    self.assertEqual(o.gate.source_sha256,BUNDLED_PRIMARY_SHA256.lower())
                    fresh=o.runtime.recoverer(o.facts(),'synthetic source coherence check')
                    self.assertIs(type(fresh.controller),control.SoftwarePairController)
                self.assertEqual(owners[0].facade.source_controller.integral,.3)
                self.assertEqual((tuple(ledger.actual_positive_s),len(ledger.issues),ledger.inherited_at),old_ledger)
                self.assertTrue(a.stop(False))
                with self.assertRaisesRegex(ValueError,'Stop lock'):a.start(intent)
                a.reset_emergency();a.start(intent)
                self.assertEqual(tuple(a._native_engines.values()),owners)
                self.assertEqual(owners[0].runtime.unhealed_faults,1)
                self.assertEqual(ledger.inherited_at,anchor)
                self.assertTrue(a.stop(False));a.connect_and_stop(connection);a.reset_emergency();a.start(intent)
                self.assertNotEqual(a._native_ledger.session_id,session)
                self.assertIs(a._native_ledger,ledger)
                self.assertTrue(all(o not in owners for o in a._native_engines.values()))
                self.assertTrue(all(o.installed_session_id==ledger.session_id for o in a._native_engines.values()))
                self.assertEqual(ledger.inherited_at,anchor)
                self.assertGreater(a._native_startup.remaining(time.monotonic()),0.)
            finally:a.close()

if __name__=='__main__':unittest.main(verbosity=2)
