"""Final native proposal gate. Engines receive Facts, never this owner object.

This is an isolated port, not a replacement for InterlockSupervisor. Writers
supplied here must be the existing native serialized interlock/deadline paths.
"""
from dataclasses import dataclass,replace
from backup_control import Facts, PhysicalFactsError, finite
from algorithm_runtime import AlgorithmFault
from native_ledger import NativeSafetyError
from interlock import InterlockFault


@dataclass(frozen=True)
class PreparedPrimarySource:
    module: object
    port: object
    recoverer: object
    health_probe: object
    digest: str
    expected_port: object
    expected_epoch: int


class NativeEngineGate:
    def __init__(self,runtime,ledger,authority,*,clock,write_gate,should_stop,enable_writer,off_writer):
        if any(cls not in runtime.safety_exceptions for cls in (NativeSafetyError,InterlockFault)):
            raise ValueError('NativeSafetyError and InterlockFault must be outside the algorithm-fault boundary')
        self.runtime=runtime;self.ledger=ledger;self.authority=authority
        self.clock=clock;self.write_gate=write_gate;self.should_stop=should_stop
        self.enable_writer=enable_writer;self.off_writer=off_writer
        self.primary_controller=getattr(runtime.primary,'controller',None)
        self.source_epoch=0;self.source_sha256=None;self.source_receipts=[]
        self.backup_source_sha256=None
        self.committed_profile_identity=(authority.profile[1] if authority.profile is not None else None)
        self._facts_epochs={}
        self.execution_contexts={}
        self.last_status='observing'

    def install_primary_source(self,module,port,*,recoverer,health_probe,source_sha256):
        """Native-only coherent brain/factory/source switch, no physical restore.

        Caller must stage the new brain from safe actual observations (or a
        reviewed healthy migration), not from a quarantined checkpoint. The
        existing server hot path refuses managed engines until this install is
        coordinated with the pair facade in a future combined integration.
        """
        prepared=self.prepare_primary_source(module,port,recoverer=recoverer,
            health_probe=health_probe,source_sha256=source_sha256)
        with self.write_gate:
            self.validate_prepared_source(prepared)
            return self.commit_prepared_source(prepared)

    def prepare_primary_source(self,module,port,*,recoverer,health_probe,source_sha256):
        controller=getattr(port,'controller',None)
        if (not isinstance(source_sha256,str) or len(source_sha256)!=64
                or any(c not in '0123456789abcdefABCDEF' for c in source_sha256)
                or controller is None or controller.__class__ is not module.SoftwarePairController
                or not callable(recoverer) or not callable(health_probe)
                or self.runtime._is_quarantined(port)):
            raise NativeSafetyError('Unbound or dirty primary source installation')
        self.runtime._check_port(port)
        def source_factory(facts,last_fault):
            candidate=recoverer(facts,last_fault)
            if candidate is not None and getattr(candidate,'controller',None).__class__ is not module.SoftwarePairController:
                raise AlgorithmFault('Recovery returned a different source epoch')
            return candidate
        return PreparedPrimarySource(module,port,source_factory,health_probe,source_sha256.lower(),
            self.runtime.primary,self.source_epoch)

    def validate_prepared_source(self,prepared):
        if (not isinstance(prepared,PreparedPrimarySource)
                or self.runtime.primary is not prepared.expected_port or self.source_epoch!=prepared.expected_epoch
                or self.runtime._is_quarantined(prepared.port)):
            raise NativeSafetyError('Source preparation was superseded')

    def commit_prepared_source(self,prepared):
        """Owner holds common writer + app locks and prevalidated ALL pairs.

        No algorithm callback, deepcopy, file or transport operation occurs.
        Physical ledger/deadline/Stop state is not modified.
        """
        old=self.runtime.primary
        self.runtime._retire(old)
        self.runtime.primary=prepared.port;self.runtime.recoverer=prepared.recoverer
        self.runtime.health_probe=prepared.health_probe
        self.runtime.pending=None;self.runtime.failback_ready=None
        self.runtime.shadow_frames=0;self.runtime.shadow_since=None;self.runtime.shadow_context=None
        self.primary_controller=prepared.port.controller;self.source_epoch+=1
        previous=self.source_sha256;self.source_sha256=prepared.digest
        receipt=(self.source_epoch,self.source_sha256,previous,prepared.module.ALGORITHM_VERSION,
            self.clock(),self.ledger.session_id,self.ledger.sequence,self.ledger.stop_revision)
        self.source_receipts.append(receipt)
        return receipt

    def observe_actual_primary(self,facts):
        port=self.runtime.primary
        if port is None or self.runtime._is_quarantined(port):return None
        facts.check()  # Required facts are outside the algorithm exception boundary.
        try:return self.runtime._call(port.observe,facts)  # Actual-only, never step/replay.
        except AlgorithmFault as exc:
            self.runtime._fault(facts,exc)
            raise
        except Exception:
            self.runtime._retire(port)
            if self.runtime.primary is port:self.runtime.primary=None
            raise  # Physical/unknown faults propagate; dirty brain is still retired.

    def facts(self,*,pair,target,limits,armed_profile_valid,context_id,backup_qualified=False,
              handoff_safe=False,active_mode='NORMAL',active_nominal_s=0.,active_deadline=None,
              active_reserved_remaining_s=0.,feedback_interval_s=1.,token=None,committed_profile_identity=None,
              active_admission=None):
        l=self.ledger;frame=l.frame;now=self.clock()
        if frame is None:raise PhysicalFactsError('No actual native frame')
        ids=(1,2) if pair=='temperature' else (3,4) if pair=='humidity' else None
        if ids is None:raise PhysicalFactsError('Unknown pair')
        rows=[frame.channels[i-1] for i in ids]
        if any(r[1] is None for r in rows+list(frame.channels[:2])):
            raise PhysicalFactsError('Required native PV/T unavailable')
        enabled=[r for r in rows if not r[-1]]
        if len(enabled)>1:raise PhysicalFactsError('Opposing outputs enabled')
        direction=(-1 if enabled[0][0]==ids[0] else 1) if enabled else 0
        if direction:
            try:active_mode,active_nominal_s,active_deadline,active_reserved_remaining_s=l.active_identity(enabled[0][0],now)
            except NativeSafetyError as exc:raise PhysicalFactsError(str(exc)) from exc
        if committed_profile_identity is not None:self.committed_profile_identity=committed_profile_identity
        ceilings=tuple(replace(limit,minimum_off_s=max(limit.minimum_off_s,
            10. if pair=='humidity' and limit.direction<0 else 5.)) for limit in limits)
        result=Facts(session_id=frame.session_id,sequence=frame.sequence,now=now,observed_at=frame.observed_at,
            target_revision=frame.target_revision,stop_revision=frame.stop_revision,
            pv=sum(r[1] for r in rows)/2.,target=target,
            temperature=sum(r[1] for r in frame.channels[:2])/2.,active_direction=direction,
            output_fraction=enabled[0][3]/100. if enabled else 0.,outputs_known=not l.outputs_uncertain,
            # Armed native profile health is mandatory. Optional full-profile
            # token absence revokes prior/certificate authority only; it must
            # not stop otherwise healthy selected-pair raw primary control.
            required_sensors_valid=True,physical_profile_valid=bool(armed_profile_valid),
            stop_requested=self.should_stop() or l.stop_latched,limits=ceilings,
            active_mode=active_mode,active_nominal_s=active_nominal_s,active_deadline=active_deadline,
            active_reserved_remaining_s=active_reserved_remaining_s,feedback_interval_s=feedback_interval_s,
            active_admission=active_admission,
            # Stable physical/source identity is separate from receipt freshness.
            # context_id is a native-owned stable operating-scope label, never PV/time.
            physical_context_id=repr((frame.session_id,pair,frame.target_revision,self.source_epoch,
                self.committed_profile_identity,context_id)),
            backup_qualified=backup_qualified,handoff_safe=handoff_safe,
            native_attestation=token)
        result.check()
        self._facts_epochs[id(result)]=(self.authority.session_id,self.authority.revision)
        if len(self._facts_epochs)>64:self._facts_epochs.pop(next(iter(self._facts_epochs)))
        return result

    def evaluate(self,facts):
        # Firmware-enabled but freshly reported zero MV is not a second ON
        # opportunity. Native startup observation/deadline owns it; no engine
        # may reserve another permission while waiting for first positive MV.
        if facts.stop_requested:return self.runtime.evaluate(facts)
        if facts.active_direction and facts.output_fraction<=0.:
            return None
        return self.runtime.evaluate(facts)

    def _fresh(self,facts,*,require_token=False,require_profile_epoch=True):
        facts.check();l=self.ledger;now=self.clock()
        if (self.should_stop() or l.stop_latched or l.outputs_uncertain or l.frame is None
                or facts.key!=(l.session_id,l.sequence,l.target_revision,l.stop_revision)
                or not 0.<=now-l.frame.observed_at<=3.):
            raise NativeSafetyError('Native Stop/target/session/frame superseded proposal')
        if require_profile_epoch and self._facts_epochs.get(id(facts))!=(self.authority.session_id,self.authority.revision):
            raise NativeSafetyError('Native profile admission epoch changed')
        if require_token and not self.authority.matches(facts.native_attestation,now):
            raise NativeSafetyError('Native profile token missing/stale/revoked')

    def commit(self,evaluation,facts,*,pair):
        if self.should_stop() or self.ledger.stop_latched:
            self.off_writer(pair)
            raise NativeSafetyError('Native Stop superseded proposal')
        if evaluation is None:raise NativeSafetyError('No engine proposal while native startup is pending')
        decision=evaluation.decision
        if decision.direction==0:
            # OFF precedes any possibly faulty engine commit and never needs a
            # token, model or fresh permission. Stop remains native-owned.
            self.off_writer(pair)
            return self.runtime.commit(evaluation,facts,actuated=True)
        with self.write_gate:
            if evaluation is not self.runtime.pending or evaluation.facts_key!=facts.key:
                raise NativeSafetyError('Proposal already consumed or superseded')
            self._fresh(facts,require_profile_epoch=not bool(facts.active_direction))
            if facts.target is None:raise NativeSafetyError('Disabled pair cannot enable')
            if decision.direction*(facts.pv-facts.target)>=(.5 if pair=='temperature' else 1.):
                self.off_writer(pair);raise NativeSafetyError('Native raw overshoot guard')
            if facts.active_direction:
                lease=facts.active_admission
                if lease is not None and (not self.ledger.matches_admission_lease(lease,self.clock())
                        or self.authority.profile is None or lease.profile_digest!=self.authority.profile[1]):
                    return self._defer(evaluation,facts,pair,'native_admission_lease_expired',off=True)
                if decision.new_permission or decision.direction!=facts.active_direction:
                    self.off_writer(pair);raise NativeSafetyError('New/opposite permission while active')
                matching=[r for r in facts.limits if r.direction==facts.active_direction and r.mode==facts.active_mode]
                safe=False
                for limit in matching:
                    future=(facts.feedback_interval_s if facts.active_deadline is None
                            else max(0.,facts.active_deadline-self.clock()))+limit.reserve_s
                    if future<=0. or future>facts.active_reserved_remaining_s:continue
                    if limit.engineering:
                        # Tracking-only permission: original full lease, real
                        # raw brake, and finite exposure. No latent cost claim.
                        if lease is not None and lease.provenance==limit.provenance:safe=True
                        continue
                    if pair=='humidity' and facts.active_direction>0:
                        cost=max(limit.pending_upper,self.ledger.pending_positive_upper(self.clock()))+limit.uncertainty
                    else:cost=limit.pending_upper+limit.uncertainty+limit.response_upper_per_s*future
                    if cost<=facts.active_direction*(facts.target-facts.pv)+limit.deviation_limit:safe=True
                if not safe:
                    return self._defer(evaluation,facts,pair,'reserved_exposure_complete',off=True)
                # Existing immutable deadline stays in the native writer.
                try:
                    accepted=self.runtime.commit(evaluation,facts,actuated=True)
                    if accepted:self._fresh(facts,require_profile_epoch=False)
                except Exception:
                    self.off_writer(pair);raise
                if not accepted:self.off_writer(pair)
                return accepted
            if not decision.new_permission:raise NativeSafetyError('Unreserved inactive ON')
            if not finite(decision.nominal_s) or decision.nominal_s<=0.:raise NativeSafetyError('Invalid nominal')
            ids=(1,2) if pair=='temperature' else (3,4) if pair=='humidity' else None
            if ids is None:raise NativeSafetyError('Unknown pair')
            channel=ids[1] if decision.direction>0 else ids[0]
            if channel==1:return self._defer(evaluation,facts,pair,'passive_cooling')
            matches=[r for r in facts.limits if r.direction==decision.direction and r.mode==decision.mode
                and r.provenance==decision.limit_provenance and r.minimum_s<=decision.nominal_s<=r.maximum_s]
            if not matches:raise NativeSafetyError('No independent native ceiling')
            limit=matches[0];require_token=limit.provenance!='generic'
            self._fresh(facts,require_token=require_token)
            exposure=decision.nominal_s+limit.reserve_s
            if self.ledger.remaining_off(channel,self.clock())>0. or limit.off_remaining_s>0.:
                return self._defer(evaluation,facts,pair,'native_rest_pending')
            if exposure>limit.remaining_exposure_s:return self._defer(evaluation,facts,pair,'native_exposure_wait')
            if limit.engineering:
                # Ledger accounting remains16/ALLactual+possible+reserved.
                # The explicitly different engineering authority does not
                # counterfeit a finite old-history response upper.
                policy=getattr(self,'engineering_owner',None)
                if policy is None or not policy.authorizes(limit,facts,decision):
                    return self._defer(evaluation,facts,pair,'engineering_authority_expired')
                pending=0.;gain=16.
            elif channel==4:
                pending=max(limit.pending_upper,self.ledger.pending_positive_upper(self.clock()))
                gain=max(16.,limit.response_upper_per_s) if limit.provenance=='generic' else limit.response_upper_per_s
                if limit.provenance=='generic' and self.ledger.rolling_exposure_upper(self.clock())+exposure>12.:
                    return self._defer(evaluation,facts,pair,'native_wetting_wait')
                recent=[r for r in self.ledger.issues if r.channel==4 and self.clock()-r.issued_at<=900.
                    and not r.qualified_at_admission]
                if limit.provenance=='generic' and len(recent)>=6:
                    return self._defer(evaluation,facts,pair,'native_permission_wait')
            else:pending=limit.pending_upper;gain=limit.response_upper_per_s
            cost=pending+limit.uncertainty+gain*exposure
            if not limit.engineering and cost>decision.direction*(facts.target-facts.pv)+limit.deviation_limit:
                return self._defer(evaluation,facts,pair,'native_headroom_wait')
            token=facts.native_attestation
            binding=(getattr(token,'session_id',None),getattr(token,'revision',None),getattr(token,'profile_digest',None))
            issue=self.ledger.issue(channel,self.clock(),source=evaluation.engine+':'+limit.provenance,
                nominal_s=decision.nominal_s,exposure_upper_s=exposure,gain_upper=gain,token_binding=binding,mode=decision.mode,
                execution_context=self.execution_contexts.get(decision.mode,()),
                qualified_at_admission=limit.provenance!='generic' and not limit.engineering,
                source_sha256=self.backup_source_sha256 if evaluation.engine=='backup' else self.source_sha256,
                source_epoch=self.source_epoch)
            try:
                if not self.runtime.commit(evaluation,facts,actuated=True):return False
                self._fresh(facts,require_token=require_token)
                self.enable_writer(channel,decision,issue)
                self.last_status='issued'
                return True
            except Exception:
                self.off_writer(pair)
                raise  # Issue/reservation retained, never replayed or refunded.

    def commit_reviewed_primary(self,evaluation,facts,reference,*,pair):
        """Original healthy policy keeps its reviewed admission, not generic16.

        This authority belongs ONLY to a source-bound clean evaluation that the
        facade explicitly marks reviewed. Recovered/untrusted ports cannot use
        it. Independent fallback certificates remain a separate authority.
        """
        if (reference is None or evaluation.engine!='primary'
                or evaluation.owner is not self.runtime.primary
                or self.runtime._is_quarantined(evaluation.owner)
                or getattr(reference,'facts_key',None)!=facts.key
                or not isinstance(getattr(reference,'source_sha256',None),str)
                or reference.source_sha256.lower()!=str(self.source_sha256).lower()):
            raise NativeSafetyError('Unbound reviewed primary evaluation')
        decision=evaluation.decision
        if self.should_stop() or self.ledger.stop_latched:
            self.off_writer(pair);raise NativeSafetyError('Native Stop superseded reviewed primary')
        if decision.direction==0:
            self.off_writer(pair)
            return self.runtime.commit(evaluation,facts,actuated=True)
        with self.write_gate:
            self._fresh(facts,require_profile_epoch=False)
            if evaluation is not self.runtime.pending:raise NativeSafetyError('Reviewed proposal superseded')
            if (getattr(reference,'root_primary_trial',False) and decision.new_permission
                    and not facts.active_direction):
                owner=getattr(self,'engineering_owner',None)
                if (owner is None or not owner.trial(self.clock()) or owner.trial_engine()!='primary'
                        or not self.authority.matches(facts.native_attestation,self.clock())):
                    return self._defer(evaluation,facts,pair,'controlled_primary_trial_profile_wait')
                self._fresh(facts,require_token=True,require_profile_epoch=False)
            if facts.target is None:raise NativeSafetyError('Disabled pair cannot enable')
            if decision.direction*(facts.pv-facts.target)>=(.5 if pair=='temperature' else 1.):
                return self._defer(evaluation,facts,pair,'native_raw_guard',off=bool(facts.active_direction))
            if facts.active_direction:
                if decision.new_permission or decision.direction!=facts.active_direction:
                    return self._defer(evaluation,facts,pair,'native_opposite_wait',off=True)
                accepted=self.runtime.commit(evaluation,facts,actuated=True)
                self._fresh(facts,require_profile_epoch=False)
                return accepted
            channel=(2 if decision.direction>0 else 1) if pair=='temperature' else (4 if decision.direction>0 else 3)
            if channel==1:return self._defer(evaluation,facts,pair,'passive_cooling')
            if not decision.new_permission:raise NativeSafetyError('Reviewed inactive ON needs permission')
            if self.ledger.remaining_off(channel,self.clock())>0.:
                return self._defer(evaluation,facts,pair,'native_rest_pending')
            # Unknown planning price is explicitly None, not fabricated from
            # cf or a later linked domain. Native observed/gap water still uses
            # the full generic envelope for fallback after confirmed OFF.
            engineering=reference.price_authority=='INDICATED_FEEDBACK_ENGINEERING_V1'
            bound=None
            if engineering:
                # Primitive copied INSIDE evaluate_once: no primary callback
                # at commit, no actuator-gain/certificate/latent-water claim.
                bound=reference.engineering_exposure_upper_s
                if not finite(bound) or bound<decision.nominal_s:
                    raise NativeSafetyError('Unbound engineering exposure')
            issue=self.ledger.issue(channel,self.clock(),source=('primary:indicated-feedback-engineering' if engineering
                    else 'primary:reviewed-primary-policy'),
                nominal_s=decision.nominal_s,exposure_upper_s=bound,gain_upper=16.,mode=decision.mode,
                execution_context=self.execution_contexts.get(decision.mode,()),source_sha256=self.source_sha256,
                source_epoch=self.source_epoch)
            try:
                if not self.runtime.commit(evaluation,facts,actuated=True):return False
                self._fresh(facts,require_token=bool(getattr(reference,'root_primary_trial',False)),require_profile_epoch=False)
                self.enable_writer(channel,decision,issue);self.last_status='reviewed_primary_issued' 
                return True
            except Exception:
                self.off_writer(pair);raise

    def _defer(self,evaluation,facts,pair,status,*,off=False):
        # Ordinary finite-capacity waits are not communication/output faults or
        # degradation triggers. No permission, reservation or ENABLE is issued.
        if off:self.off_writer(pair)
        self.runtime.commit(evaluation,facts,actuated=False)
        self.last_status=status
        return False
