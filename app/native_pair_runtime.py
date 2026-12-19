"""Explicit managed-only pair boundary, retaining existing native writers."""
from dataclasses import replace
import hashlib
import json
import time
from datetime import datetime,timezone
from timebase import eastern_iso
from algorithm_runtime import AlgorithmRuntime
from interlock import InterlockFault
from native_engine_gate import NativeEngineGate
from native_ledger import NativeSafetyError
from native_input_partition import NativeInputPartition
from native_refresh import RefreshRequest
from backup_control import finite


class NativePairRuntime:
    def __init__(self,app,pair,facade,backup,ceilings,*,policy=None,backup_qualified=False):
        self.app=app;self.pair=pair;self.facade=facade;self.ceilings=ceilings
        self.backup_qualified=bool(backup_qualified)
        self.runtime=AlgorithmRuntime(facade.port,backup,recoverer=facade.recoverer,
            health_probe=facade.health_probe,policy=policy,safety_exceptions=(NativeSafetyError,InterlockFault))
        facade.bind_runtime(self.runtime)
        self.gate=NativeEngineGate(self.runtime,app._native_ledger,app._native_context,
            clock=time.monotonic,write_gate=app.write_gate,should_stop=app.emergency.is_set,
            enable_writer=self._enable,off_writer=self._off)
        from backup_control import BackupController
        from native_qualification import BACKUP_SHA
        if type(backup) is BackupController:self.gate.backup_source_sha256=BACKUP_SHA
        self.gate.execution_contexts=dict(SHORT=(app._mist.quantum_s,15.),NORMAL=(app._mist.quantum_s,15.),
            TIMED_LONG=(app._mist.quantum_s,15.,'mist-bounded-v1'))
        self._turn=None;self._channels=None
        self.dispatch_issue=None
        self.installed_session_id=app._native_ledger.session_id
        self._profile_object=None;self._profile_identity=None
        self._last_epoch_receipt=None
        self.input_partition=NativeInputPartition(app._native_ledger)
        self.last_input_partition=None
        self.last_credit_recheck=None
        from native_engineering import NativeEngineeringOwner
        self.engineering=NativeEngineeringOwner(app,pair.name)
        self.gate.engineering_owner=self.engineering
        facade._engineering_owner=self.engineering

    def record_epoch(self):
        """Memory-only native receipt; existing idle edge writer persists it.

        Never enter a controller/model or perform durable I/O in this hook.
        """
        r=self.runtime;g=self.gate
        key=(g.source_epoch,g.source_sha256,r.mode,r.total_algorithm_faults,r.backup_entries,
            r.failbacks,r.last_recovery_at,r.last_fault_sequence)
        if key==self._last_epoch_receipt:return
        mist=self.app._mist
        if len(mist.pending)>=mist.capacity:
            raise NativeSafetyError('Native epoch receipt capacity exhausted')
        at=time.monotonic()
        stamp=datetime.fromtimestamp(mist.utc_anchor+at-mist.mono_anchor,timezone.utc).isoformat(timespec='milliseconds')
        mist.pending.append(dict(event='native_algorithm_epoch',at=at,monotonic_s=at,timestamp=stamp,
            timestamp_eastern=eastern_iso(stamp),channel=None,run_id=(self.app.run or {}).get('id'),
            pair=self.pair.name,session_id=self.app._native_ledger.session_id,source_epoch=g.source_epoch,
            source_sha256=g.source_sha256,engine=r.mode,algorithm_faults=r.total_algorithm_faults,
            backup_entries=r.backup_entries,failbacks=r.failbacks,last_fault_sequence=r.last_fault_sequence,
            last_fault=str(r.last_fault)[:240] if r.last_fault is not None else None,
            status=g.last_status,target_revision=self.app._native_ledger.target_revision,
            stop_revision=self.app._native_ledger.stop_revision))
        self._last_epoch_receipt=key

    def facts(self):
        app=self.app;now=time.monotonic();pair=self.pair
        limits=self.ceilings.snapshot(pair=pair.name,now=now,feedback_interval_s=1.)
        limits+=self.engineering.limits(now,pair.target,self.gate.source_sha256,self.gate.source_epoch)
        frame=app._native_ledger.frame
        def off_remaining(r):
            channel=pair.low_channel if r.direction>0 else pair.high_channel
            if frame is not None and not frame.channels[channel-1][-1]:return 0.
            return max(r.off_remaining_s,app.supervisor.output_off_remaining(channel,now),max(0.,pair.blocked_until-now))
        limits=tuple(replace(r,off_remaining_s=off_remaining(r)) for r in limits)
        channels=app.channels if self._channels is None else self._channels
        token=app._native_context_snapshot(channels,now)
        quality_candidate=False
        port=self.runtime.primary
        # Optional I/O scheduling reads trusted actual-observer metadata only.
        # Never execute private model code while constructing native Facts.
        observer=(getattr(port,'actual_observer',None)
            if port is not None and not self.runtime._is_quarantined(port) else None)
        if observer is not None and not observer.reviewed_primary:
            at=observer.evidence_at
            quality_candidate=bool(observer.evidence_sequence>=0 and isinstance(at,(int,float))
                and not isinstance(at,bool) and 0.<=now-at<=120.) or observer.postfault_profile_wanted
        needs_profile=bool(self.engineering.needs_profile(now) and
            (self.runtime.mode=='backup' or self.engineering.trial(now)) or quality_candidate or
            self.ceilings.needs_attestation(pair.name,now) and
            (self.runtime.mode=='backup' or observer is None or not observer.reviewed_primary))
        if needs_profile and (token is None or token.expires_at-now<=1.5):
            run=app.run or {}
            identity=tuple(getattr(self.ceilings,'identity',()))
            app.request_native_context_refresh(RefreshRequest(
                'native-prior-'+pair.name+'-'+str(app._native_context.revision),
                app._native_context.session_id,run.get('id'),run.get('target_revision',0),
                app.stop_intent_revision,identity))
        profile=(app.run or {}).get('hardware_profile')
        if profile is not self._profile_object:
            self._profile_object=profile
            self._profile_identity=hashlib.sha256(json.dumps(profile,sort_keys=True,separators=(',',':'),
                allow_nan=False).encode()).hexdigest() if isinstance(profile,dict) else None
        return self.gate.facts(pair=pair.name,target=pair.target,limits=limits,
            armed_profile_valid=bool(app.supervisor.armed and not app.supervisor.fault),
            context_id='native-software-'+app.supervisor.control_mode,token=token,
            committed_profile_identity=self._profile_identity,
            backup_qualified=bool(self.backup_qualified or self.ceilings.backup_scope_qualified(pair.name,now,1.,target=pair.target) or self.engineering.qualified(now,pair.target)), 
            active_admission=(self.ceilings.active_admission(pair.name,now) or self.engineering.lease(now)),
            handoff_safe=bool(frame and all(row[-1] for row in frame.channels)
                and not app._mist.active and not app._mist.deadline.off_required))

    def tick(self,controller,pair,channels,stamp,wall):
        if pair is not self.pair or pair.control is not self.facade:
            raise NativeSafetyError('Managed pair ownership mismatch')
        if self.app.supervisor.control_engine!='software':
            raise NativeSafetyError('Managed native port supports Software pair feedback only')
        self._turn=(controller,stamp,wall);self._channels=channels
        try:
            facts=self.facts()
            self.app._native_startup.observe(facts.now,channels=self._channels)
            thermal=self.app._native_startup.thermal_eligibility(facts.now)
            thermal_context={key:thermal[key] for key in ('thermal_startup_ready','thermal_startup_policy',
                'thermal_startup_scope','thermal_startup_reason')}
            if pair.active_channel is not None and self._channels[pair.active_channel-1]['output_disabled']:
                # A newly observed OFF is not permission to replay ENABLE while
                # the previous native latch still owns the interval.
                self.app.supervisor._record_off(pair,facts.observed_at)
                return self._channels
            allowed=self.app.supervisor._identification_allowed(pair)
            authority=self.app.supervisor._output_authority(pair,self._channels,pair.active_channel,
                facts.output_fraction*100.)
            self.facade.set_native_context(mode=self.app.supervisor.control_mode,
                output_block_reason=authority['output_block_reason'],identification_allowed=allowed,evaluation_at=facts.now,
                external_pending_upper=(self.app._native_startup.remaining(facts.now) if pair.name=='humidity' else 0.),
                **thermal_context)
            self.facade.drain_actual_callbacks(facts)
            if self._captured_frame_stale(facts):
                if self.gate.should_stop() or self.app._native_ledger.stop_latched:
                    self._off(pair.name)
                    raise NativeSafetyError('Native Stop superseded captured frame')
                # No primary sample/step/permission from a superseded FE. Only
                # the original bounded SHORT may coast to its existing deadline.
                keep=False
                if pair.active_channel is not None:
                    try:
                        mode,nominal,deadline,remaining=self.app._native_ledger.active_identity(pair.active_channel,time.monotonic())
                        issue=self.app._native_ledger.dispatched_open_issue(pair.active_channel)
                        reviewed=bool(issue and issue.exposure_upper_s is None
                            and issue.source=='primary:reviewed-primary-policy'
                            and str(issue.source_sha256).lower()==str(self.gate.source_sha256).lower()
                            and issue.source_epoch==self.gate.source_epoch)
                        frame=self.app._native_ledger.frame
                        ids=(pair.high_channel,pair.low_channel)
                        pv=[frame.channels[c-1][1] for c in ids]
                        direction=1 if pair.active_channel==pair.low_channel else -1
                        raw_safe=bool(all(v is not None for v in pv) and facts.target is not None
                            and direction*(sum(pv)/2.-facts.target)<(.5 if pair.name=='temperature' else 1.))
                        lease=facts.active_admission
                        lease_safe=bool(lease is None and not issue.qualified_at_admission
                            or lease is not None and self.app._native_ledger.matches_admission_lease(lease,time.monotonic()))
                        keep=bool(mode in ('SHORT','TIMED_LONG') and deadline is not None
                            and time.monotonic()<deadline and (remaining>0. or reviewed) and raw_safe and lease_safe
                            and not self.app._native_ledger.outputs_uncertain
                            and facts.target_revision==self.app._native_ledger.target_revision
                            and facts.stop_revision==self.app._native_ledger.stop_revision
                            and not self.app._native_ledger.frame.channels[pair.active_channel-1][-1])
                    except NativeSafetyError:pass
                    if not keep:self._off(pair.name)
                pair.phase='buffer'
                return self._channels
            diagnostics=self.facade.diagnostics
            startup_warning=diagnostics.pop('native_startup_warning',None)
            if startup_warning is not None:
                if diagnostics.get('warning')==startup_warning:diagnostics['warning']=''
                for key in ('native_startup_stage','native_startup_wait_reason',
                        'native_startup_remaining_s','native_startup_remaining_upper','native_history_decay_remaining_s'):
                    diagnostics.pop(key,None)
                if diagnostics.get('response_status')=='observing':
                    diagnostics.pop('response_status',None)
                    diagnostics.pop('coast_remaining_s',None)
                if diagnostics.get('decision')=='native_prior_history_coast':
                    diagnostics.pop('decision',None)
                    if diagnostics.get('reason')=='native_prior_history_coast':diagnostics.pop('reason',None)
            self._feedback_diagnostics(facts,allowed,authority)
            self.facade.accept_frame_output(facts)
            if pair.name=='humidity':
                self.last_input_partition=self.input_partition.snapshot(facts.now,self.facade)
                self.facade.set_native_context(mode=self.app.supervisor.control_mode,
                    output_block_reason=authority['output_block_reason'],identification_allowed=allowed,
                    evaluation_at=facts.now,
                    external_pending_upper=self.last_input_partition['external_pending_upper'],
                    unrepresented_positive_span=self.last_input_partition['unrepresented_positive_span'],
                    rolling_wetting_s=(lambda x:x if finite(x) else None)(
                        self.engineering.effective_wetting(facts.now)),**thermal_context)
            transition=getattr(self.app,'_target_transition',None)
            if (pair.name=='humidity' and transition is not None and transition.dry_only
                    and (facts.active_direction>0 or facts.pv<=facts.target+1.)):
                # No negative raw correction is warranted here. Observe genuine
                # idle feedback BEFORE any imperative Step can reserve a RAW,
                # bridge or indicated MIST request. The remaining domain is
                # above the unchanged core/native +1 positive-output hard guard.
                if facts.active_direction:
                    self._off(pair.name)
                    facts=self.facts()
                    self.facade.drain_actual_callbacks(facts)
                    self.facade.accept_frame_output(facts)
                self.facade.observe_idle(facts.now,facts.pv,allowed)
                pair.phase='buffer'
                self.facade.diagnostics.update(native_allocation_deferred='transition_dry_only_before_step')
                return self._channels
            if (pair.name=='humidity' and not facts.active_direction
                    and not self.engineering.trial(facts.now)
                    and self.app._native_startup.pre_evaluation_wait(facts,reserve_s=1.5)):
                self.facade.observe_idle(stamp,facts.pv,allowed)
                pair.phase='buffer'
                startup=self.app._native_startup.wait_diagnostics(facts.now)
                self.facade.diagnostics.update(requested_direction=0,decision='native_prior_history_coast',
                    reason='native_prior_history_coast',learning=False,response_status='observing',
                    coast_remaining_s=startup['native_startup_remaining_s'],
                    warning=startup['native_startup_warning'],**startup)
                return self._channels
            if not facts.active_direction and (stamp<pair.blocked_until or stamp<pair.enable_deferred_until):
                self.facade.observe_idle(stamp,facts.pv,allowed)
                pair.phase='buffer'
                return self._channels
            if not facts.active_direction and pair.enable_deferred_until:
                self.facade.finish_enable_deferred(stamp,facts.pv)
                pair.enable_deferred_until=0.;pair.enable_warning=''
            if pair.name=='humidity' and facts.active_direction>0 and facts.output_fraction<=0.:
                issue=self.app._native_ledger.dispatched_open_issue(4)
                enabled=self.app._native_ledger.enable_returns.get(issue.permission_id) if issue else None
                if issue is None:raise NativeSafetyError('Pending MIST lacks native issue identity')
                if facts.now>=(enabled if enabled is not None else issue.issued_at)+15.:
                    self._off(pair.name)
                    self.facade.diagnostics.update(requested_direction=0,decision='native_mist_startup_timeout',
                        reason='native_mist_startup_timeout')
                    return self._channels
            if self.app.supervisor.control_mode=='single' and pair.target is not None:
                direction=facts.active_direction or pair.single_direction
                reached=(pair.reached or abs(facts.pv-pair.target)<=pair.stop_band
                    or direction>0 and facts.pv>=pair.target-pair.stop_band
                    or direction<0 and facts.pv<=pair.target+pair.stop_band)
                if reached:
                    self._off(pair.name);pair.reached=True;pair.phase='reached'
                    self.facade.diagnostics.update(requested_direction=0,decision='target_reached',reason='target_reached')
                    return self._channels
            self.facade.consume_actual(('sample',facts.session_id,facts.sequence),facts,
                event_kind='sample',at=facts.observed_at,direction=facts.active_direction,
                reported_output=facts.output_fraction*100.,
                identification_allowed=allowed)
            if self.engineering.inject_controlled_fault(self.runtime,self.gate,facts):
                evaluation=self.engineering.recover_controlled_fault(self.runtime,facts)
            elif self.engineering.trial(facts.now):
                evaluation=self.engineering.evaluate_trial(self.runtime,facts,self.gate.source_sha256)
            else:
                evaluation=(self.runtime.evaluate(facts) if self.facade.reviewed_policy_active else self.gate.evaluate(facts))
            if evaluation is None:return self._channels
            self._feedback_diagnostics(facts,allowed,authority)
            self.facade.set_native_decision(evaluation.decision)
            reference=self.facade.primary_evaluation_reference(evaluation,facts)
            transition=getattr(self.app,'_target_transition',None)
            if (pair.name=='humidity' and transition is not None and transition.dry_only
                    and evaluation.decision.direction>0):
                # A lower-RH channel can cross the ordinary mean target while
                # the higher channel is not yet dry enough. No second Step or
                # issued permission: use the existing clean allocation deferral.
                # Core +1 guard prevents final positive allocations in this
                # remaining PV domain; pre-Step branch covers every lower PV.
                if reference is not None:self.facade.defer_primary_allocation(reference)
                self.runtime.commit(evaluation,facts,actuated=False)
                if facts.active_direction>0:self._off(pair.name)
                pair.phase='buffer'
                self.facade.diagnostics.update(native_allocation_deferred='transition_dry_only')
                return self._channels
            self.facade.diagnostics.update(native_engine=self.runtime.mode,
                native_source_sha256=self.gate.source_sha256,native_source_epoch=self.gate.source_epoch,
                native_runtime_status=evaluation.decision.status,native_recovery_quality=self.facade.recovery_quality(),native_engineering=self.engineering.snapshot())
            if reference is None:
                self.facade.diagnostics.update(decision=evaluation.decision.status,
                    reason=evaluation.decision.status,requested_direction=evaluation.decision.direction,
                    duty=evaluation.decision.duty)
            if reference is not None:
                demand=dict(reference.raw).get('demand',evaluation.decision.direction)
                demand_channel=pair.low_channel if demand>0. else pair.high_channel if demand<0. else None
                if not facts.active_direction and demand_channel is not None and self.app.supervisor.output_off_remaining(demand_channel)>0.:
                    self.facade.defer_primary_allocation(reference)
                    self.runtime.commit(evaluation,facts,actuated=False)
                    pair.phase='buffer'
                    return self._channels
                if (pair.name=='humidity' and not facts.active_direction and evaluation.decision.new_permission
                        and evaluation.decision.direction>0 and self._input_credit_fell(facts)):
                    # Ordinary allocation wait: the next real frame evaluates with the fresh complement.
                    self.facade.defer_primary_allocation(reference)
                    self.runtime.commit(evaluation,facts,actuated=False)
                    self.facade.diagnostics.update(native_allocation_deferred='input_credit_changed')
                    pair.phase='buffer'
                    return self._channels
                if evaluation.decision.direction and self._captured_frame_stale(facts):
                    if self.gate.should_stop() or self.app._native_ledger.stop_latched:
                        self._off(pair.name)
                        raise NativeSafetyError('Native Stop superseded evaluated frame')
                    self.facade.defer_primary_allocation(reference)
                    self.runtime.commit(evaluation,facts,actuated=False)
                    # A superseded active snapshot cannot extend its ownership.
                    if facts.active_direction:self._off(pair.name)
                    pair.phase='buffer'
                    return self._channels
                committed=self.gate.commit_reviewed_primary(evaluation,facts,reference,pair=pair.name)
            else:committed=self.gate.commit(evaluation,facts,pair=pair.name)
            if committed and evaluation.failback_proof is not None:
                self.facade.authorize_reviewed_failback(evaluation,facts)
            elif committed:self.facade.authorize_recovered_primary(evaluation,facts)
            return self._channels
        finally:
            self._turn=None
            self.record_epoch()

    def _feedback_diagnostics(self,facts,allowed,authority):
        """Current-frame display fields, including observation-only returns."""
        gate=self.app.supervisor._temperature_gate
        self.facade.diagnostics.update(feedback_basis='pair_mean',feedback_channel=None,
            feedback_pv=facts.pv,sensor_direction_conflict=False,feedback_conflict=False,
            feedback_selection_reason=self.pair.feedback_selection_reason,**authority,
            identification_allowed=allowed,identification_gate_reason=gate.get('reason'),
            temperature_trend_per_s=gate['trend_per_s'],temperature_trend_span_s=gate['span_s'],
            **self.app._native_startup.thermal_eligibility(facts.now))

    def _captured_frame_stale(self,facts):
        ledger=self.app._native_ledger
        return (facts.key!=(ledger.session_id,ledger.sequence,ledger.target_revision,ledger.stop_revision)
            or not self.facade.frame_output_current(facts))

    def _input_credit_fell(self,facts):
        """Did evaluation move input the preview complement relied on to a smaller price?

        Same input, same clock, no second evaluation. Costs and the fitted model stay as they are.
        """
        if self.gate.should_stop() or self.app._native_ledger.stop_latched:return False  # Stop keeps its commit path.
        self.last_credit_recheck=self.input_partition.snapshot(facts.now,self.facade)
        return self.last_credit_recheck['external_pending_upper']>self.last_input_partition['external_pending_upper']+1e-9

    def _off(self,pair_name):
        pair=self.pair
        if pair_name!=pair.name:raise NativeSafetyError('OFF pair mismatch')
        if self._turn is None:raise NativeSafetyError('Native OFF writer requires owner turn')
        controller,stamp,wall=self._turn
        if pair.active_channel is not None or pair.may_be_active or any(
                not self._channels[c-1]['output_disabled'] for c in (pair.high_channel,pair.low_channel)):
            self._channels=self.app.supervisor._disable_pair(controller,pair,stamp,wall)

    def _enable(self,channel,decision,issue):
        if self._turn is None:raise NativeSafetyError('Native ENABLE writer requires owner turn')
        controller,stamp,wall=self._turn;pair=self.pair;supervisor=self.app.supervisor
        if channel not in (pair.high_channel,pair.low_channel):raise NativeSafetyError('ENABLE pair mismatch')
        supervisor._check_stop()
        self.dispatch_issue=issue;before=self.app._native_ledger.sequence
        try:channels,enabled=supervisor._enable_pair(controller,pair,channel,stamp,wall,self._channels)
        finally:self.dispatch_issue=None
        self._channels=channels
        if not enabled:return  # Original issued reservation is retained; no replay.
        pair.active_channel=channel;pair.control_direction=decision.direction
        if supervisor.control_mode=='single':pair.single_direction=decision.direction
        pair.phase=pair.high_phase if channel==pair.high_channel else pair.low_phase
        at=supervisor._after_io(stamp,wall)
        # Positive MV on the FE this ENABLE transaction returned: that receipt is the canonical input
        # time for the ledger and model. Deadlines keep the transaction's real return in mist_hooks.
        ledger=self.app._native_ledger;frame=ledger.frame
        if (channel==4 and frame is not None and frame.session_id==ledger.session_id and frame.sequence>before
                and not frame.channels[3][-1] and frame.channels[3][3]>0.
                and frame.channels[3][3]==channels[3].get('output')
                and frame.observed_at==getattr(controller,'last_snapshot_received_at',frame.observed_at)
                and issue.issued_at<=frame.observed_at<=at):
            at=frame.observed_at
        ledger.record_enabled(issue,at)
        self.facade.transition(decision.direction,at,reported_output=channels[channel-1].get('output',0.))
        if supervisor.mist_hooks is not None:supervisor.mist_hooks.bind_enabled(pair,channel,at)

    def actual_requests(self):
        ledger=self.app._native_ledger
        return tuple(dict(permission_id=r.permission_id,issued_at=r.issued_at,channel=r.channel,
            nominal_s=r.nominal_s,mode=r.mode,original_reserved_s=r.exposure_upper_s,
            source=r.source,target_revision=r.target_revision,execution_context=r.execution_context,
            source_sha256=r.source_sha256,source_epoch=r.source_epoch,
            enabled_returned_at=ledger.enable_returns.get(r.permission_id),
            token_binding=r.token_binding,session_id=r.session_id,
            first_positive_at=ledger.issue_first_positive.get(r.permission_id),
            confirmed_off_at=ledger.off_confirmations.get(r.permission_id),
            startup_window_s=self.app._mist.native_startup_window(r.permission_id),
            actual_positive_s=ledger.issue_actual.get(r.permission_id,0.),
            possible_s=ledger.issue_possible.get(r.permission_id,0.))
            for r in ledger.issues if r.channel in (self.pair.high_channel,self.pair.low_channel))

    def actual_replay(self):
        return tuple(self.app._native_ledger.frames)
