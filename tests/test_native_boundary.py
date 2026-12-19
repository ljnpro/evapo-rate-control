"""Pure/in-memory native ownership tests; no serial or Qt application."""
import copy
from dataclasses import replace
import importlib.util
import json
from pathlib import Path
import struct
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import patch

P=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(P/'dependencies'));sys.path.insert(0,str(P/'app'))
from native_context import NativeContextAuthority
from native_refresh import IdleProfileRefresh,RefreshRequest
from native_ledger import NativeLedger,NativeSafetyError
from native_engine_gate import NativeEngineGate
from interlock import InterlockFault
from backup_control import BackupController,FeedbackConfig,DoseLimit,Decision,PhysicalFactsError
from algorithm_runtime import AlgorithmRuntime,QuarantinePrimaryPort,AlgorithmFault,ShadowHealth
from protocol import SerialController,ProfileReadCancelled,SerialTransactionError
import protocol
from test_host_candidate import channels,FakeDashboard,quit_command


class Clock:
    def __init__(self):self.now=10.
    def __call__(self):return self.now


class ProfileReadTests(unittest.TestCase):
    def device(self,stop=None):
        clock=Clock();device=SerialController('COM99');calls=[];base=channels()
        params=[dict(c['parameters']) for c in base]
        def read(register,*,retry=True):
            self.assertFalse(retry);calls.append(register);clock.now+=.1
            if stop is not None:stop(register)
            return params if register==0xFD else base
        device._read=read
        return device,clock,calls
    def patches(self,clock):
        return patch.multiple(protocol,parse_snapshot=lambda x:copy.deepcopy(x),parse_parameters=lambda x,d:copy.deepcopy(x))
    def test_FE_FD_FE_actual_receipt_times_and_no_retry(self):
        device,clock,calls=self.device()
        with self.patches(clock),patch.object(protocol.time,'monotonic',clock):
            result=device.read_profile_snapshot(should_cancel=lambda:False)
        self.assertEqual(calls,[0xFE,0xFD,0xFE]);self.assertAlmostEqual(result['parameters_received_at'],10.2)
        self.assertAlmostEqual(result['observed_at'],10.3)
        self.assertEqual(result['channels'][3]['parameters']['hy'],.2)
    def test_Stop_between_frames_discards_cache_and_never_sends_next_frame(self):
        for phase,count in ((0xFE,1),(0xFD,2)):
            event=threading.Event();device,clock,calls=self.device(lambda register:event.set() if register==phase else None)
            with self.patches(clock),patch.object(protocol.time,'monotonic',clock):
                with self.assertRaises(ProfileReadCancelled):device.read_profile_snapshot(should_cancel=event.is_set)
            self.assertEqual(len(calls),count);self.assertEqual(device._parameters,[])
    def test_foreign_enabled_first_frame_prevents_parameter_frame(self):
        device,clock,calls=self.device()
        def snapshot(value):
            value=copy.deepcopy(value);value[3]['output_disabled']=False;return value
        with patch.object(protocol,'parse_snapshot',snapshot):
            with self.assertRaises(SerialTransactionError):device.read_profile_snapshot(should_cancel=lambda:False)
        self.assertEqual(calls,[0xFE])


class IdleRefreshTests(unittest.TestCase):
    def app(self):
        clock=Clock();a=types.SimpleNamespace();a.run=dict(id='run',target_revision=2,hardware_profile={'fake':'declared'})
        a.emergency=threading.Event();a.done=threading.Event();a.pending_stops=a._stopping=0;a.stop_intent_revision=1
        a.connected=True;a.readback_verified=True;a.channels=channels();a._native_observed_at=clock.now
        a.operations=threading.RLock();a.write_gate=threading.RLock()
        a._mist=types.SimpleNamespace(active=False,deadline=types.SimpleNamespace(off_required=False))
        a._native_context=NativeContextAuthority();a._native_context.opened();a._invalidate_native_context=lambda reason:a._native_context.invalidate(reason)
        a.accepted=[];a._accept=lambda c,observed_at=None:a.accepted.append((c,observed_at))
        reads=[]
        def reader(*,should_cancel):
            self.assertFalse(should_cancel());reads.append('full')
            return dict(channels=channels(),parameters_received_at=clock.now-.2,observed_at=clock.now-.1)
        a.controller=types.SimpleNamespace(read_profile_snapshot=reader)
        return a,clock,reads
    def test_only_requested_owned_idle_can_refresh_without_renewing_FD_age(self):
        a,clock,reads=self.app();service=IdleProfileRefresh()
        request=RefreshRequest('one',a._native_context.session_id,'run',2,1,('old-proof',))
        self.assertIsNone(service.service(a,clock.now));self.assertFalse(reads)
        service.request(request);a._mist.active=True
        self.assertIsNone(service.service(a,clock.now));self.assertFalse(reads)
        a._mist.active=False
        with patch('native_refresh.time.monotonic',clock),patch('native_refresh.verify_profile',side_effect=lambda p,c:p):
            token=service.service(a,clock.now)
        self.assertEqual(reads,['full']);self.assertAlmostEqual(token.expires_at,12.8)
        self.assertEqual(token.target_revision,2);self.assertEqual(service.result,'verified')
        a._native_context.invalidate('Stop')
        self.assertFalse(a._native_context.matches(token,clock.now))
    def test_pending_stop_epoch_or_unknown_output_never_starts_refresh(self):
        for mutation in ('stop','revision','output'):
            a,clock,reads=self.app();service=IdleProfileRefresh()
            service.request(RefreshRequest('one',a._native_context.session_id,'run',2,1))
            if mutation=='stop':a.emergency.set()
            elif mutation=='revision':a.stop_intent_revision+=1
            else:a.channels[0]['output_disabled']=False
            self.assertIsNone(service.service(a,clock.now));self.assertFalse(reads)


class DashboardRefreshTests(unittest.TestCase):
    def test_real_Dashboard_request_public_protocol_verify_and_token_no_periodic_FD(self):
        root=P.parents[2];sys.path.insert(0,str(root/'app/vendor'))
        from server import Dashboard,SimulationController
        class MemoryDevice(SerialController):
            def __init__(self,*args,**kwargs):
                super().__init__(*args,**kwargs);self.sim=SimulationController();self.reads=[]
            def connect(self):return self.read_snapshot()
            def close(self):pass
            def _read(self,register,*,retry=True):
                self.reads.append(register)
                if register==0xFE:
                    return b'\x00\x68'+b''.join(struct.pack('>hhBB',round(c['pv']*10),round(c['sp']*10),c['output'],1+(64 if c['output_disabled'] else 0)) for c in self.sim.read_snapshot())
                if register==0xFD:
                    data=bytearray(124);data[1]=104
                    struct.pack_into('>h',data,2,18);struct.pack_into('>h',data,4,10)
                    for i,params in enumerate(self.sim.read_parameters()):
                        for offset,name in enumerate(protocol.CHANNEL_PARAMETERS):
                            value=params[name]*(10 if name in protocol.SCALED_PARAMETERS else 1)
                            struct.pack_into('>h',data,2+(6+14*i+offset)*2,round(value))
                    return bytes(data)
                raise AssertionError('No other protocol command allowed')
            def set_setpoint(self,channel,value):self.sim.set_setpoint(channel,value)
            def set_hysteresis(self,channel,value):self.sim.set_hysteresis(channel,value)
            def set_output_disabled(self,channel,disabled):
                self.sim.set_output_disabled(channel,disabled);return self.read_snapshot()
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            app=Dashboard(Path(directory)/'runs',factory=MemoryDevice)
            try:
                app.connect_and_stop(dict(mode='serial',port='COM99',baudrate=9600,address=1))
                app.start(dict(setpoints=[21.3,21.3,None,None],control_mode='hold',control_engine='software'))
                old=app._native_context.profile
                app._native_context.profile=(old[0]-10.,old[1],old[2])
                request=RefreshRequest('explicit',app._native_context.session_id,app.run['id'],app.run['target_revision'],app.stop_intent_revision)
                app.request_native_context_refresh(request);before=app.controller.reads.count(0xFD)
                app.poll_once()
                self.assertEqual(app._native_refresh.result,'verified')
                self.assertEqual(app.controller.reads.count(0xFD),before+1)
                token=app.supervisor.pairs[0].control.native_context_attestation
                self.assertIsNotNone(token);self.assertEqual(token.profile_verified_at,app.controller.last_parameters_received_at)
                app.poll_once();self.assertEqual(app.controller.reads.count(0xFD),before+1)
                self.assertEqual(app._native_ledger.frame.session_id,app._native_context.session_id)
                # Pair-only legacy hot replacement must never split a managed
                # runtime from its primary brain/source factory.
                original=app.supervisor.pairs[0].control
                app._native_engines['temperature']=object()
                (app.data_dir/'control-update.json').write_text(json.dumps(dict(request_id='managed-reject')),encoding='utf8')
                app._check_control_update()
                self.assertEqual(app.control_update_result['status'],'rejected')
                self.assertIs(app.supervisor.pairs[0].control,original)
            finally:app.close()


class LedgerTests(unittest.TestCase):
    def test_actual_gap_permission_pending_survive_engine_change_pruning_and_reconnect(self):
        l=NativeLedger('session');l.observe(channels(),0.)
        self.assertEqual(l.pending_positive_upper(10.),float('inf'))
        l.adopt_native_history_bound(0.,0.)
        issue=l.issue(4,10.,source='primary:generic',nominal_s=.25,exposure_upper_s=.8,mode='SHORT');l.claim_dispatch(issue)
        on=channels();on[3].update(output_disabled=False,output=100.)
        l.observe(on,10.1);l.observe(on,10.3);l.observe(channels(),10.5)
        self.assertAlmostEqual(l.actual_positive_s[3],.4);self.assertAlmostEqual(l.issue_possible[issue.permission_id],.1)
        self.assertAlmostEqual(l.pending_positive_upper(10.5),8.)
        totals=tuple(l.actual_positive_s);l.observe(channels(),950.)
        self.assertTrue(l.pending_positive_upper(950.)>0.)
        self.assertEqual(tuple(l.actual_positive_s),totals)
        l.invalidate_continuity('another-handle');l.observe(channels(),951.)
        self.assertEqual(tuple(l.actual_positive_s),totals);self.assertEqual(len(l.issues),1)
    def test_failed_or_unknown_OFF_cannot_disappear_on_new_handle(self):
        l=NativeLedger('old');l.observe(channels(),0.);l.adopt_native_history_bound(0.,0.)
        issue=l.issue(4,5.,source='primary:generic',nominal_s=.25,exposure_upper_s=.5);l.claim_dispatch(issue)
        l.invalidate_continuity('new');l.observe(channels(),6.)
        self.assertNotIn(issue.permission_id,l.off_confirmations)
        self.assertEqual(l.pending_positive_upper(6.),float('inf'))
        with self.assertRaises(NativeSafetyError):l.claim_dispatch(issue)


class SimplePort:
    atomic_proposals=True
    def __init__(self,decision):self.decision=decision;self.calls=0;self.on_commit=None
    def propose(self,facts):self.calls+=1;return types.SimpleNamespace(facts_key=facts.key,decision=self.decision)
    def commit(self,p,actuated=True):
        if self.on_commit:self.on_commit()


class EngineGateTests(unittest.TestCase):
    def setup_gate(self,*,provenance='generic'):
        clock=Clock();l=NativeLedger('session');l.observe(channels(),0.);l.adopt_native_history_bound(0.,0.);l.observe(channels(),10.)
        a=NativeContextAuthority();a.opened();l.session_id=a.session_id
        a.verified(channels(),10.,parameters_received_at=9.9);token=a.snapshot(channels(),10.)
        decision=Decision(1,1.,.25,'SHORT','declared-test',True,0.,provenance)
        primary=SimplePort(decision);backup=BackupController(FeedbackConfig(1.,2.))
        runtime=AlgorithmRuntime(primary,backup,safety_exceptions=(NativeSafetyError,InterlockFault))
        event=threading.Event();writes=[]
        def dispatch(c,d,i):l.claim_dispatch(i);writes.append(('ON',c,i.permission_id))
        gate=NativeEngineGate(runtime,l,a,clock=clock,write_gate=threading.RLock(),should_stop=event.is_set,
            enable_writer=dispatch,off_writer=lambda p:writes.append(('OFF',p)))
        limit=DoseLimit(1,'SHORT',.25,.25,.5,16.,0.,1.,1.,12.,provenance=provenance,attestation_revision=token.revision)
        facts=gate.facts(pair='humidity',target=90.,limits=(limit,),armed_profile_valid=True,context_id='declared-test',token=token)
        return gate,facts,clock,primary,event,writes
    def test_commit_reserves_once_before_wire_and_engine_cannot_replay_or_refund(self):
        gate,facts,clock,primary,event,writes=self.setup_gate();evaluation=gate.evaluate(facts)
        self.assertTrue(gate.commit(evaluation,facts,pair='humidity'))
        self.assertEqual(writes[0][0],'ON');self.assertEqual(len(gate.ledger.issues),1)
        with self.assertRaises((NativeSafetyError,PhysicalFactsError)):gate.commit(evaluation,facts,pair='humidity')
        self.assertEqual(len([x for x in writes if x[0]=='ON']),1)
    def test_Stop_or_token_expiry_during_engine_commit_keeps_reservation_but_never_ON(self):
        for case in ('stop','expiry'):
            gate,facts,clock,primary,event,writes=self.setup_gate(provenance='separately-qualified-test')
            primary.on_commit=event.set if case=='stop' else lambda:setattr(clock,'now',14.)
            evaluation=gate.evaluate(facts)
            with self.assertRaises(NativeSafetyError):gate.commit(evaluation,facts,pair='humidity')
            self.assertEqual(len(gate.ledger.issues),1);self.assertFalse(any(x[0]=='ON' for x in writes))
            self.assertEqual(writes[-1][0],'OFF')
    def test_full_wetting_upper_floor_and_unknown_history_are_independent(self):
        gate,facts,clock,primary,event,writes=self.setup_gate()
        self.assertEqual(facts.limits[0].minimum_off_s,5.)
        gate.ledger.inherited_pending_upper=100.
        self.assertFalse(gate.commit(gate.evaluate(facts),facts,pair='humidity'))
        self.assertEqual(gate.last_status,'native_headroom_wait')
        self.assertFalse(gate.ledger.issues);self.assertFalse(writes)
    def test_actual_observer_fault_quarantines_before_any_more_dirty_callback(self):
        gate,facts,clock,primary,event,writes=self.setup_gate()
        brain=types.SimpleNamespace(calls=0)
        def observer(c,f):c.calls+=1;raise AttributeError('pure observer failure')
        port=QuarantinePrimaryPort(brain,evaluate_once=lambda c,f:Decision(),observe_actual=observer,health=lambda c,f:None)
        gate.runtime.primary=port
        with self.assertRaises(AlgorithmFault):gate.observe_actual_primary(facts)
        self.assertIsNone(gate.observe_actual_primary(facts));self.assertEqual(brain.calls,1)
        self.assertFalse(gate.ledger.issues);self.assertFalse(writes)
    def test_native_exception_boundary_and_stable_context_are_separate_from_fresh_token(self):
        gate,facts,clock,primary,event,writes=self.setup_gate()
        self.assertIn(InterlockFault,gate.runtime.safety_exceptions)
        gate.authority.verified(channels(),10.,parameters_received_at=9.9)
        newtoken=gate.authority.snapshot(channels(),10.)
        fresh=gate.facts(pair='humidity',target=90.,limits=facts.limits,armed_profile_valid=True,
            context_id='declared-test',token=newtoken)
        self.assertEqual(facts.physical_context_id,fresh.physical_context_id)
        with self.assertRaises(NativeSafetyError):gate.commit(gate.runtime.evaluate(facts),facts,pair='humidity')
        self.assertFalse(writes);self.assertFalse(gate.ledger.issues)
    def test_enabled_zero_power_waits_without_new_permission_and_Stop_still_OFF(self):
        gate,facts,clock,primary,event,writes=self.setup_gate()
        self.assertTrue(gate.commit(gate.evaluate(facts),facts,pair='humidity'))
        on=channels();on[3].update(output_disabled=False,output=0.)
        gate.ledger.observe(on,10.1);clock.now=10.1
        pending=gate.facts(pair='humidity',target=90.,limits=facts.limits,armed_profile_valid=True,context_id='declared-test')
        before=primary.calls
        self.assertIsNone(gate.evaluate(pending));self.assertEqual(primary.calls,before)
        self.assertEqual(len(gate.ledger.issues),1)
        event.set()
        stopped=gate.evaluate(pending)
        with self.assertRaises(NativeSafetyError):gate.commit(stopped,pending,pair='humidity')
        self.assertEqual(writes[-1][0],'OFF');self.assertEqual(len(gate.ledger.issues),1)
    def test_source_epoch_replaces_brain_factory_and_receipt_without_physical_reset(self):
        gate,facts,clock,primary,event,writes=self.setup_gate();l=gate.ledger
        import control
        new_brain=control.SoftwarePairController('humidity')
        def port_for(brain):
            return QuarantinePrimaryPort(brain,evaluate_once=lambda c,f:Decision(),observe_actual=lambda c,f:None,
                health=lambda c,f:ShadowHealth(f.key,f.physical_context_id,'not-qualified',f.sequence,False,checked_at=f.now,expires_at=f.now))
        port=port_for(new_brain)
        before=(tuple(l.actual_positive_s),len(l.issues),l.stop_revision,l.sequence)
        receipt=gate.install_primary_source(control,port,recoverer=lambda f,e:port_for(control.SoftwarePairController('humidity')),
            health_probe=lambda p,f:p.health(f),source_sha256='d27b4afed809367a6b6bf38f5a57ec83e4b738fc69daba9c6270fa96995495d2')
        self.assertIs(gate.runtime.primary.controller,new_brain);self.assertIs(gate.primary_controller,new_brain)
        self.assertEqual(receipt[0],1);self.assertEqual(gate.source_epoch,1)
        recovered=gate.runtime.recoverer(facts,'typed fault');self.assertIsInstance(recovered.controller,control.SoftwarePairController)
        self.assertEqual(before,(tuple(l.actual_positive_s),len(l.issues),l.stop_revision,l.sequence));self.assertFalse(writes)


class QuitRaceTests(unittest.TestCase):
    def test_fast_terminal_receipt_cannot_be_overwritten_by_late_queued(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            d=FakeDashboard(directory);command=quit_command(d)
            d.normal_quit_handler=lambda c:d.target_commands._ack(d,c['command_id'],'applied')
            d.target_commands._lifecycle(d,command)
            result=__import__('json').loads((d.target_commands.receipts/'quit-unique.json').read_text())
            self.assertEqual(result['status'],'applied')


if __name__=='__main__':unittest.main(verbosity=2)
