"""Read-only startup display and real early-return checks; no device I/O."""
from pathlib import Path
import hashlib
import importlib.util
import math
import sys
import threading
from types import SimpleNamespace
import unittest

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'app'),str(ROOT/'app/vendor')]
from backup_control import Facts,BackupController,FeedbackConfig
from interlock import InterlockSupervisor,InterlockFault
from native_ledger import NativeLedger,NativeSafetyError
from native_context import NativeContextAuthority
from native_engine_gate import NativeEngineGate
from native_input_partition import NativeInputPartition
from algorithm_runtime import AlgorithmRuntime
from native_pair_runtime import NativePairRuntime
from native_startup import NativeStartupHistory
from control_bridge import D27BPrimaryFacade,ActualEvent,_apply_thermal_startup_context,_bounded_clone
import control


def channels():
    return [dict(id=i,pv=45. if i<3 else 40.,sp=45. if i<3 else 55.,
        output=0.,output_disabled=True,decimals=1,parameters={}) for i in range(1,5)]


class StartupDiagnosticsTests(unittest.TestCase):
    def fixture(self):
        ledger=NativeLedger('offline-session');ledger.observe(channels(),0.)
        supervisor=InterlockSupervisor(clock=lambda:0.)
        supervisor.control_engine='software';supervisor.control_mode='hold';supervisor.armed=True
        supervisor.operating_setpoints=tuple(c['sp'] for c in channels())
        supervisor.pairs[0].target=45.
        supervisor._temperature_gate=dict(allowed=True,reason='temperature_steady',
            trend_per_s=.001,span_s=29.)
        app=SimpleNamespace(_native_ledger=ledger,supervisor=supervisor,
            run=dict(id='offline-run',target_revision=0,hardware_profile=dict(
                retained_setpoints=list(supervisor.operating_setpoints))),
            control_owned=True,emergency=threading.Event(),pending_stops=0,_stopping=0)
        startup=NativeStartupHistory(app);app._native_startup=startup;startup.begin_run('offline-run',0.)
        return app,startup

    def test_decay_countdown_is_analytical_and_never_restarts_or_debits_history(self):
        app,startup=self.fixture();ledger=app._native_ledger
        before=(startup.anchor,startup.upper,ledger.inherited_at,ledger.inherited_pending_upper,
            list(ledger.actual_positive_s),list(ledger.issues))
        deadline=90.+90.*math.log(2880./.1)
        for now in (0.,60.,500.,1000.):
            d=startup.wait_diagnostics(now)
            self.assertEqual(d['native_startup_stage'],'thermal_observation')
            self.assertAlmostEqual(d['native_history_decay_remaining_s'],deadline-now)
            self.assertEqual(d['native_startup_remaining_s'],0.)
            self.assertAlmostEqual(d['native_startup_remaining_upper'],startup.remaining(now))
            self.assertIn('within target ±1.5 °C for 60s',d['native_startup_warning'])
            self.assertTrue(startup.pre_evaluation_wait(
                Facts(ledger.session_id,ledger.sequence,now,now,0,0,40.,55.,45.),reserve_s=1.5))
        self.assertEqual(before,(startup.anchor,startup.upper,ledger.inherited_at,
            ledger.inherited_pending_upper,list(ledger.actual_positive_s),list(ledger.issues)))

    def test_observation_stage_has_no_false_ready_countdown(self):
        app,startup=self.fixture();d=startup.wait_diagnostics(1100.)
        self.assertEqual(d['native_startup_stage'],'thermal_observation')
        self.assertEqual(d['native_startup_remaining_s'],0.)
        self.assertEqual(d['native_startup_wait_reason'],'temperature_history')
        self.assertIn('both probes',d['native_startup_warning'])
        self.assertFalse(startup.retired)

    def test_thermal_ready_does_not_confirm_predictor_or_retire_unknown_history(self):
        app,startup=self.fixture()
        app.supervisor._temperature_gate.update(allowed=False,reason='temperature_drifting')
        for now in range(0,61):
            app._native_ledger.observe(channels(),float(now));startup.observe(float(now))
        d=startup.wait_diagnostics(60.)
        self.assertEqual(d['native_startup_stage'],'ready')
        self.assertTrue(d['thermal_startup_ready'])
        self.assertEqual(len(d['thermal_startup_scope']),6)
        self.assertEqual(d['native_startup_wait_reason'],'temperature_band_60s')
        self.assertGreater(d['native_startup_remaining_upper'],2800.)
        f=Facts(app._native_ledger.session_id,app._native_ledger.sequence,60.,60.,0,0,40.,55.,45.)
        self.assertFalse(startup.pre_evaluation_wait(f,reserve_s=1.5))
        self.assertFalse(startup.retired)
        self.assertFalse(app.supervisor._temperature_gate['allowed'])
        self.assertEqual(app._native_ledger.inherited_pending_upper,2880.)

    def test_both_probes_gap_invalid_and_scope_changes_reset_eligibility(self):
        for mutation in ('outside','invalid','gap','profile','target','session'):
            app,startup=self.fixture()
            for now in range(0,61):
                app._native_ledger.observe(channels(),float(now));startup.observe(float(now))
            self.assertTrue(startup.thermal_eligibility(60.)['thermal_startup_ready'])
            c=channels();now=61.
            if mutation=='outside':c[0]['pv']=43.;c[1]['pv']=47.  # Mean is still exactly target.
            elif mutation=='invalid':c[0]['pv']=None
            elif mutation=='gap':now=64.
            elif mutation=='profile':app.run['hardware_profile']=dict(app.run['hardware_profile'])
            elif mutation=='target':
                app.run['target_revision']=1
                app._native_ledger.set_intent(target_revision=1,stop_revision=0,stopped=False)
            elif mutation=='session':app._native_ledger.invalidate_continuity('new-session')
            app._native_ledger.observe(c,now);startup.observe(now)
            self.assertFalse(startup.thermal_eligibility(now)['thermal_startup_ready'],mutation)
        app,startup=self.fixture()
        for now in range(0,61):
            app._native_ledger.observe(channels(),float(now));startup.observe(float(now))
        self.assertFalse(startup.thermal_eligibility(64.)['thermal_startup_ready'])
        self.assertEqual(startup.thermal_eligibility(64.)['thermal_startup_reason'],'temperature_observation_stale')

    def test_humidity_only_retains_finite_legacy_coast_without_fabricating_thermal_ready(self):
        app,startup=self.fixture();app.supervisor.pairs[0].target=None
        f=Facts(app._native_ledger.session_id,app._native_ledger.sequence,60.,60.,0,0,40.,55.,45.)
        self.assertTrue(startup.pre_evaluation_wait(f,reserve_s=1.5))
        self.assertEqual(startup.wait_diagnostics(60.)['native_startup_stage'],'decay')
        self.assertGreater(startup.wait_diagnostics(60.)['native_startup_remaining_s'],900.)
        for now in range(1030,1101):
            app._native_ledger.observe(channels(),float(now));startup.observe(float(now))
        self.assertTrue(startup.retired)
        f=Facts(app._native_ledger.session_id,app._native_ledger.sequence,1100.,1100.,0,0,40.,55.,45.)
        self.assertFalse(startup.pre_evaluation_wait(f,reserve_s=1.5))
        self.assertFalse(startup.thermal_eligibility(1100.)['thermal_startup_ready'])
        self.assertGreater(startup.remaining(1100.),0.)

    def owner(self,app,startup,now=100.):
        ledger=app._native_ledger;ledger.observe(channels(),now)
        pair=app.supervisor.pairs[1];pair.target=55.;pair.mean_pv=40.
        pair.blocked_until=7.;pair.enable_deferred_until=9.
        facade=SimpleNamespace(diagnostics={},set_native_context=lambda **kw:None,
            drain_actual_callbacks=lambda facts:None,accept_frame_output=lambda facts:None)
        facade.idle=[];facade.observe_idle=lambda *args:facade.idle.append(args)
        pair.control=facade
        authority=dict(output_block_reason=None,authority_limited=False,authority_margin=15.)
        app.supervisor._output_authority=lambda *args:authority
        owner=object.__new__(NativePairRuntime)
        owner.app=app;owner.pair=pair;owner.facade=facade
        owner._turn=owner._channels=None
        owner.facts=lambda:Facts(ledger.session_id,ledger.sequence,ledger.frame.observed_at,
            ledger.frame.observed_at,0,0,40.,55.,45.)
        owner._captured_frame_stale=lambda facts:False
        owner.input_partition=SimpleNamespace(snapshot=lambda now,*args:dict(
            external_pending_upper=startup.remaining(now),unrepresented_positive_span=None))
        owner.engineering=SimpleNamespace(trial=lambda now:False,effective_wetting=lambda now:0.)
        owner.record_epoch=lambda:None
        return owner,pair,facade

    def test_real_coast_early_return_publishes_feedback_gate_and_warning_without_timer_changes(self):
        app,startup=self.fixture();app.supervisor._temperature_gate.update(
            allowed=False,reason='temperature_regime_settle')
        owner,pair,facade=self.owner(app,startup)
        before=(pair.blocked_until,pair.enable_deferred_until,startup.anchor,startup.upper,
            tuple(app._native_ledger.actual_positive_s),len(app._native_ledger.issues))
        result=owner.tick(None,pair,channels(),100.,100.)
        d=facade.diagnostics
        self.assertEqual(len(result),4);self.assertEqual(len(facade.idle),1)
        self.assertEqual(d['decision'],'native_prior_history_coast')
        self.assertEqual(d['response_status'],'observing')
        self.assertEqual(d['feedback_pv'],40.);self.assertEqual(d['feedback_basis'],'pair_mean')
        self.assertFalse(d['identification_allowed'])
        self.assertEqual(d['identification_gate_reason'],'temperature_regime_settle')
        self.assertEqual(d['temperature_trend_per_s'],.001)
        self.assertEqual(d['temperature_trend_span_s'],29.)
        self.assertEqual(d['native_startup_remaining_s'],60.)
        self.assertEqual(d['coast_remaining_s'],d['native_startup_remaining_s'])
        self.assertEqual(d['warning'],d['native_startup_warning'])
        self.assertEqual(before,(pair.blocked_until,pair.enable_deferred_until,startup.anchor,startup.upper,
            tuple(app._native_ledger.actual_positive_s),len(app._native_ledger.issues)))

    def test_finished_coast_clears_own_warning_but_preserves_another_warning(self):
        for replacement in (None,'Another controller warning'):
            app,startup=self.fixture();owner,pair,facade=self.owner(app,startup)
            owner.tick(None,pair,channels(),100.,100.)
            if replacement:facade.diagnostics['warning']=replacement
            for now in range(101,161):
                app._native_ledger.observe(channels(),float(now));startup.observe(float(now))
            pair.blocked_until=200.
            owner.tick(None,pair,channels(),160.,160.)
            self.assertNotIn('native_startup_remaining_s',facade.diagnostics)
            self.assertNotIn('response_status',facade.diagnostics)
            self.assertNotIn('decision',facade.diagnostics)
            self.assertEqual(facade.diagnostics['warning'],replacement or '')

    def test_snapshot_projects_valid_countdown_without_mutating_control_deadlines(self):
        app,startup=self.fixture();owner,pair,facade=self.owner(app,startup)
        owner.tick(None,pair,channels(),100.,100.)
        app.supervisor._off_since.update({i:0. for i in range(1,5)})
        before=(pair.blocked_until,pair.enable_deferred_until)
        self.assertAlmostEqual(app.supervisor.snapshot(100.)['humidity']['remaining_s'],
            facade.diagnostics['native_startup_remaining_s'])
        for invalid in (True,-1.,float('nan'),float('inf'),'900'):
            facade.diagnostics['native_startup_remaining_s']=invalid
            self.assertEqual(app.supervisor.snapshot(100.)['humidity']['remaining_s'],0.)
        facade.diagnostics['native_startup_remaining_s']=900.
        facade.diagnostics['decision']='other_wait'
        self.assertEqual(app.supervisor.snapshot(100.)['humidity']['remaining_s'],0.)
        self.assertEqual(before,(pair.blocked_until,pair.enable_deferred_until))

    def test_snapshot_projects_live_feedback_wait_from_original_off_age_only(self):
        app,startup=self.fixture();supervisor=app.supervisor
        pair=supervisor.pairs[0];pair.mean_pv=44.8;pair.phase='buffer';pair.active_channel=None
        pair.control=SimpleNamespace(diagnostics=dict(decision='minimum_dwell',min_dwell_s=10.,off_dwell_s=7.))
        supervisor._off_since.update({i:0. for i in range(1,5)})
        original=(pair.blocked_until,pair.enable_deferred_until,dict(supervisor._off_since))
        self.assertEqual(supervisor.snapshot(107.)['temperature']['remaining_s'],3.)
        pair.control.diagnostics['min_dwell_s']=20.
        self.assertEqual(supervisor.snapshot(107.)['temperature']['remaining_s'],13.)
        pair.control.diagnostics['min_dwell_s']=5.
        self.assertEqual(supervisor.snapshot(107.)['temperature']['remaining_s'],0.)
        pair.control.diagnostics.update(decision='tracking_headroom_wait',preferred_off_s=30.)
        self.assertEqual(supervisor.snapshot(107.)['temperature']['remaining_s'],23.)
        for invalid in (True,-1.,float('nan'),float('inf'),'30'):
            pair.control.diagnostics['preferred_off_s']=invalid
            self.assertEqual(supervisor.snapshot(107.)['temperature']['remaining_s'],0.)
        pair.control.diagnostics['preferred_off_s']=30.
        supervisor.armed=False
        self.assertEqual(supervisor.snapshot(107.)['temperature']['remaining_s'],0.)
        supervisor.armed=True;pair.active_channel=2
        self.assertEqual(supervisor.snapshot(107.)['temperature']['remaining_s'],0.)
        pair.active_channel=None;pair.phase='disabled'
        self.assertEqual(supervisor.snapshot(107.)['temperature']['remaining_s'],0.)
        self.assertEqual(original,(pair.blocked_until,pair.enable_deferred_until,dict(supervisor._off_since)))


class FeedbackConfigurationTests(unittest.TestCase):
    def facade(self):
        facts=Facts('offline-session',1,60.,60.,0,0,40.,55.,45.)
        facade=D27BPrimaryFacade('humidity',control,'a'*64,facts_provider=lambda:facts,
            request_provider=lambda:(),migration_provider=lambda old,module:module.SoftwarePairController('humidity'))
        return facade,facts

    def test_timing_validation_is_atomic_and_survives_clone_reset_and_new_source(self):
        facade,facts=self.facade()
        options=dict(heating_steady_off_s=10.,humidifying_off_s=7.,drying_off_s=20.)
        self.assertEqual(facade.configure_feedback_timing(options),options)
        observer=facade.port.actual_observer
        for key,value in options.items():
            self.assertEqual(getattr(facade.source_controller,key),value)
            self.assertEqual(observer.configuration[key],value)
            self.assertEqual(getattr(_bounded_clone(facade.source_controller),key),value)
        for bad in ({'heating_steady_off_s':True},{'heating_steady_off_s':4.},
                {'humidifying_off_s':121.},{'drying_off_s':9.},{'drying_off_s':float('nan')},
                {'unknown':10.},{'heating_steady_off_s':20.,'drying_off_s':999.}):
            with self.assertRaises(ValueError):facade.configure_feedback_timing(bad)
            for key,value in options.items():
                self.assertEqual(facade._configuration[key],value)
                self.assertEqual(observer.configuration[key],value)
                self.assertEqual(getattr(facade.source_controller,key),value)
        observer.consume(ActualEvent('reset',facts,'reset',60.,0,0.,receipt=(('preserve_response',True),)))
        for key,value in options.items():self.assertEqual(getattr(facade.source_controller,key),value)
        staged=facade.prepare_source(control,'b'*64)
        for key,value in options.items():self.assertEqual(getattr(staged.controller,key),value)

    def test_absent_source_keeps_configuration_for_recovery_without_execution(self):
        facade,facts=self.facade()
        facade._runtime=SimpleNamespace(primary=None,_is_quarantined=lambda port:True)
        facade.configure_feedback_timing({'heating_steady_off_s':12.})
        self.assertIsNone(facade.source_controller)
        self.assertEqual(facade._new_port(control).controller.heating_steady_off_s,12.)

    def test_thermal_bridge_preserves_pending_and_rechecks_fact_scope(self):
        facade,facts=self.facade()
        scope=('offline-session','offline-run',0,0,('profile',),45.)
        facade.set_native_context(mode='hold',output_block_reason=None,identification_allowed=False,
            external_pending_upper=2880.,thermal_startup_ready=True,
            thermal_startup_policy=NativeStartupHistory.THERMAL_POLICY,
            thermal_startup_scope=scope,thermal_startup_reason='temperature_band_60s')
        brain=facade.source_controller
        self.assertTrue(brain.mist_native_thermal_startup_ready)
        self.assertEqual(brain.response_model.external_pending_upper,2880.)
        self.assertFalse(facade.port.actual_observer.allowed)
        wrong=Facts('another-session',1,60.,60.,0,0,40.,55.,45.)
        _apply_thermal_startup_context(brain,facade.port.actual_observer.native_context,wrong)
        self.assertFalse(brain.mist_native_thermal_startup_ready)
        self.assertEqual(brain.response_model.external_pending_upper,2880.)


class NativeTickCandidateIntegrationTests(unittest.TestCase):
    def test_real_native_tick_emits_first_bounded_indicated_request_after_sixty_seconds(self):
        path=ROOT/'analysis/humidity-startup-ready-20261105/candidate/control.py'
        spec=importlib.util.spec_from_file_location('_startup_diagnostics_candidate',path)
        module=importlib.util.module_from_spec(spec);sys.modules[spec.name]=module;spec.loader.exec_module(module)
        digest=hashlib.sha256(path.read_bytes()).hexdigest()
        app,startup=StartupDiagnosticsTests().fixture();ledger=app._native_ledger
        app.supervisor._off_since.update({i:0. for i in range(1,5)})
        pair=app.supervisor.pairs[1];pair.target=55.;pair.mean_pv=40.
        app.supervisor._temperature_gate.update(allowed=False,reason='temperature_drifting')
        now=[0.]
        app.supervisor.clock=lambda:now[0]
        def facts():
            return Facts(ledger.session_id,ledger.sequence,now[0],ledger.frame.observed_at,
                ledger.target_revision,ledger.stop_revision,40.,55.,45.,
                physical_context_id='offline-profile-scope',handoff_safe=True)
        configuration=dict(mist_host_quantum_s=.25,mist_host_startup_grace_s=15.,
            mist_host_timed_capability=dict(version='mist-bounded-v1',max_s=10.,
                observe_s=.1,onset_reserve_s=.5,off_reserve_s=1.))
        facade=D27BPrimaryFacade('humidity',module,digest,facts_provider=facts,
            request_provider=lambda:(),configuration=configuration)
        pair.control=facade
        runtime=AlgorithmRuntime(facade.port,BackupController(FeedbackConfig(.5,5.)),
            recoverer=facade.recoverer,health_probe=facade.health_probe,
            safety_exceptions=(NativeSafetyError,InterlockFault))
        facade.bind_runtime(runtime)
        requests=[];off=[]
        gate=NativeEngineGate(runtime,ledger,NativeContextAuthority(),clock=lambda:now[0],
            write_gate=threading.RLock(),should_stop=lambda:False,
            enable_writer=lambda channel,decision,issue:requests.append((channel,decision,issue)),
            off_writer=lambda pair:off.append(pair))
        gate.source_sha256=digest;gate.execution_contexts={'SHORT':(.25,15.)}
        owner=object.__new__(NativePairRuntime)
        owner.app=app;owner.pair=pair;owner.facade=facade;owner.runtime=runtime;owner.gate=gate
        owner._turn=owner._channels=None;owner.facts=facts;owner.record_epoch=lambda:None
        owner.input_partition=NativeInputPartition(ledger)
        owner.engineering=SimpleNamespace(trial=lambda now:False,effective_wetting=ledger.rolling_exposure_upper,
            inject_controlled_fault=lambda *args:False,snapshot=lambda:{})
        authority=dict(output_block_reason=None,authority_limited=False,authority_margin=15.)
        app.supervisor._output_authority=lambda *args:authority
        original=(startup.anchor,startup.upper,ledger.inherited_at,ledger.inherited_pending_upper)
        for t in range(0,61):
            now[0]=float(t);ledger.observe(channels(),now[0])
            owner.tick(None,pair,channels(),now[0],now[0])
            if t<60:self.assertEqual(requests,[],t)
        self.assertEqual(len(requests),1,(facade.diagnostics,runtime.last_fault))
        channel,decision,issue=requests[0]
        self.assertEqual(channel,4);self.assertEqual(decision.nominal_s,.25)
        self.assertEqual(decision.mode,'SHORT')
        self.assertEqual(issue.source,'primary:indicated-feedback-engineering')
        self.assertTrue(math.isfinite(issue.exposure_upper_s))
        self.assertGreaterEqual(issue.exposure_upper_s,decision.nominal_s)
        self.assertTrue(facade.source_controller.mist_native_thermal_startup_ready)
        self.assertEqual(owner.last_input_partition['external_pending_upper'],2880.)
        self.assertEqual(facade.source_controller.response_model.external_pending_upper,2880.)
        self.assertEqual(original,(startup.anchor,startup.upper,ledger.inherited_at,ledger.inherited_pending_upper))
        self.assertEqual(ledger.actual_positive_s,[0.]*4);self.assertEqual(ledger.possible_gap_s,[0.]*4)
        self.assertEqual(facade.source_controller.response_model.fits,{})
        self.assertFalse(startup.retired)
        self.assertEqual(runtime.total_algorithm_faults,0)
        self.assertEqual([r for r in facade.source_controller.response_model.history if r[2]==1 and r[3]>0.],[])


if __name__=='__main__':unittest.main(verbosity=2)
