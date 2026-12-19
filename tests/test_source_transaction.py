"""In-memory all-pair source transaction; no native application or serial."""
from pathlib import Path
import sys
import types
import unittest
P=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(P/'app'),str(P/'dependencies')]
import control
from control_update import migrate_controller,ControlUpdateError
from algorithm_runtime import QuarantinePrimaryPort,ShadowHealth
from backup_control import Decision
from native_source_update import stage_all_sources,validate_all_sources,commit_all_sources
import test_native_boundary as fixtures


class TransactionFacade:
    native_managed_facade=True
    def __init__(self,brain):self.brain=brain;self.revision=0;self.fail_stage=False
    def prepare_source(self,module,digest):
        if self.fail_stage:raise ControlUpdateError('synthetic preparation failure')
        brain=migrate_controller(self.brain,module)
        def port_for(c):return QuarantinePrimaryPort(c,evaluate_once=lambda c,f:Decision(),
            observe_actual=lambda c,f:None,health=lambda c,f:None)
        return types.SimpleNamespace(controller=brain,port=port_for(brain),expected=self.revision,
            recoverer=lambda f,e:port_for(module.SoftwarePairController(brain.kind)),health_probe=lambda p,f:None)
    def validate_install(self,s):
        if s.expected!=self.revision:raise ControlUpdateError('source facade changed')
    def commit_source(self,s):self.brain=s.controller;self.revision+=1


class SourceTransactionTests(unittest.TestCase):
    def app(self):
        import threading
        pairs=[];owners={};ledgers=[]
        for kind in ('temperature','humidity'):
            gate,*_=fixtures.EngineGateTests().setup_gate()
            brain=control.SoftwarePairController(kind);facade=TransactionFacade(brain)
            gate.runtime.primary=QuarantinePrimaryPort(brain,evaluate_once=lambda c,f:Decision(),
                observe_actual=lambda c,f:None,health=lambda c,f:None)
            pair=types.SimpleNamespace(name=kind,control=facade)
            owner=types.SimpleNamespace(facade=facade,gate=gate)
            pairs.append(pair);owners[id(pair)]=owner;ledgers.append(gate.ledger)
        retained=types.SimpleNamespace(name='humidity',control=control.SoftwarePairController('humidity'))
        supervisor=types.SimpleNamespace(pairs=pairs,_device_states={'retained':[retained]})
        app=types.SimpleNamespace(supervisor=supervisor,_native_engines=owners,
            emergency=threading.Event(),_native_ledger=ledgers[0])
        return app,pairs,retained,ledgers
    def test_all_managed_brains_factories_and_retained_pair_switch_without_physical_reset(self):
        app,pairs,retained,ledgers=self.app()
        old=[p.control.brain for p in pairs];old_retained=retained.control
        before=[(l.sequence,tuple(l.actual_positive_s),len(l.issues),l.stop_revision) for l in ledgers]
        stages=stage_all_sources(app,control,'a'*64)
        self.assertTrue(all(p.control.brain is old[i] for i,p in enumerate(pairs)))
        validate_all_sources(app,stages);receipts=commit_all_sources(app,stages)
        self.assertEqual(len(receipts),2);self.assertIsNot(retained.control,old_retained)
        for i,p in enumerate(pairs):
            owner=app._native_engines[id(p)]
            self.assertIs(owner.gate.runtime.primary.controller,p.control.brain)
            self.assertIsNot(p.control.brain,old[i]);self.assertEqual(owner.gate.source_sha256,'a'*64)
            recovered=owner.gate.runtime.recoverer(None,'synthetic fault')
            self.assertIs(type(recovered.controller),control.SoftwarePairController)
            alias=QuarantinePrimaryPort(old[i],evaluate_once=lambda c,f:Decision(),
                observe_actual=lambda c,f:None,health=lambda c,f:None)
            self.assertTrue(owner.gate.runtime._is_quarantined(alias))
        self.assertEqual(before,[(l.sequence,tuple(l.actual_positive_s),len(l.issues),l.stop_revision) for l in ledgers])
    def test_second_pair_prepare_or_late_validation_failure_leaves_every_old_brain(self):
        app,pairs,retained,_=self.app();old=[p.control.brain for p in pairs]
        pairs[1].control.fail_stage=True
        with self.assertRaises(ControlUpdateError):stage_all_sources(app,control,'b'*64)
        self.assertTrue(all(p.control.brain is old[i] for i,p in enumerate(pairs)))
        pairs[1].control.fail_stage=False;stages=stage_all_sources(app,control,'b'*64)
        pairs[1].control.revision+=1
        with self.assertRaises(ControlUpdateError):validate_all_sources(app,stages)
        self.assertTrue(all(p.control.brain is old[i] for i,p in enumerate(pairs)))

if __name__=='__main__':unittest.main(verbosity=2)
