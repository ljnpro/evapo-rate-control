"""Published pure primary port and actual-observation facade.

No serial/file access. Native owners supply Facts/actual events and retain ALL
physical reservations, history, Stop, deadlines and output authority. The
unchanged primary step is called only for evaluation, never persistent shadow
learning. A bounded occasional disposable probe is explicitly discarded.
"""
from collections import deque
from dataclasses import dataclass,replace
import copy
import math
import weakref
from algorithm_runtime import (AlgorithmFault,IntegrationError,QuarantinePrimaryPort,ShadowHealth)
from backup_control import Decision,Facts,PhysicalFactsError,finite

# Declared before any check. 120s is proof evidence's own freshness; the windows compare block means.
POSTFAULT_HEALTH_S=120.
POSTFAULT_BASELINE_S=30.
POSTFAULT_RESPONSE_S=30.
POSTFAULT_MIN_FRAMES=5


@dataclass(frozen=True)
class ActualRequest:
    request_id:str
    session_id:str
    target_revision:int
    issued_at:float
    enable_at:float
    nominal_s:float
    mode:str
    context:tuple
    exposure_upper_s:float|None
    source:str='unknown'
    first_positive_at:float|None=None
    off_at:float|None=None
    startup_window_s:float|None=None

    def check(self,facts):
        if (not self.request_id or self.session_id!=facts.session_id or self.target_revision!=facts.target_revision
                or self.mode not in ('SHORT','TIMED_LONG','NORMAL') or not isinstance(self.context,tuple)
                or not all(finite(v) for v in (self.issued_at,self.enable_at,self.nominal_s))
                or self.issued_at>self.enable_at or self.nominal_s<=0.
                or self.exposure_upper_s is not None and (not finite(self.exposure_upper_s) or self.exposure_upper_s<self.nominal_s)
                or self.first_positive_at is not None and (not finite(self.first_positive_at) or self.first_positive_at<self.issued_at)
                or self.off_at is not None and (not finite(self.off_at) or self.off_at<self.enable_at)):
            raise PhysicalFactsError('Invalid actual native request provenance')


@dataclass(frozen=True)
class ActualEvent:
    event_id:str
    facts:Facts
    kind:str
    at:float
    direction:int
    output:float
    allowed:bool=False
    request:ActualRequest|None=None
    receipt:tuple=()


def _receipt_snapshot(receipt):
    if receipt is None:return ()
    if not isinstance(receipt,dict) or len(receipt)>40:raise PhysicalFactsError('receipt shape')
    values=[]
    for key,value in receipt.items():
        if not isinstance(key,str) or len(key)>80:raise PhysicalFactsError('receipt key')
        if isinstance(value,(tuple,list)):
            if len(value)>8 or not all(v is None or isinstance(v,(str,bool)) or finite(v) for v in value):
                raise PhysicalFactsError('receipt context')
            value=tuple(value)
        elif not (value is None or isinstance(value,(str,bool)) or finite(value)):raise PhysicalFactsError('receipt value')
        if isinstance(value,str) and len(value)>256:raise PhysicalFactsError('receipt text')
        values.append((key,value))
    return tuple(values)


def _validate_event(event):
    event.facts.check()
    if (not event.event_id or event.kind not in ('frame','transition','output_edge','receipt','reset','unobserved_off','unobserved_output')
            or not finite(event.at) or type(event.direction) is not int or event.direction not in (-1,0,1)
            or not finite(event.output) or not 0.<=event.output<=100.):
        raise PhysicalFactsError('Invalid actual event')
    if event.request is not None:event.request.check(event.facts)
    if event.kind=='unobserved_off' and (event.direction!=0 or event.output!=0. or event.at>event.facts.now):
        raise PhysicalFactsError('Context-free event must be confirmed actual OFF')
    if event.kind=='unobserved_output' and (event.request is None or event.at>event.facts.now):
        raise PhysicalFactsError('Unobserved output lacks immutable native request')
    if event.kind not in ('receipt','reset','unobserved_off','unobserved_output') and abs(event.at-event.facts.observed_at)>3.:
        raise PhysicalFactsError('Actual event lacks fresh measured context')


@dataclass(frozen=True)
class StagedSource:
    module:object
    source_sha256:str
    controller:object
    port:object
    recoverer:object
    health_probe:object
    journal_revision:int
    previous_source_sha256:str
    previous_port_ref:object=None
    preserved_healthy_state:bool=False


@dataclass(frozen=True)
class PrimaryEvaluationReference:
    facts_key:tuple
    source_sha256:str
    brain_identity:int
    raw:tuple
    execution_mode:str
    allocation_before:tuple
    allowed_upper:float
    price_authority:str='ORIGINAL_REVIEWED_POLICY_NOT_DECISION_COST'
    engineering_exposure_upper_s:float|None=None
    root_primary_trial:bool=False


@dataclass(frozen=True)
class AdmissionReference:
    """Audit reference only; native registry independently grants any bound."""
    source_sha256:str
    session_id:str
    target_revision:int
    physical_context_id:str
    generation:int
    fit_identity:tuple
    proof_kind:str
    proof_at:float
    mode:str
    context:tuple
    minimum_s:float
    input_upper_s:float
    gain_upper:float
    delay_s:float
    tau_s:float
    temperature_reference:float|None
    observed_pv_range:tuple
    training_end:float
    native_request_ids:tuple
    execution_rows:tuple
    authority:str='REFERENCE_NOT_NATIVE_PERMISSION'


class _ModelSink:
    """No callbacks into a dirty model; no confidence or tail authority."""
    generation=-1
    pilot=None
    def __init__(self):self.fits={}
    def observe_environment(self,*a,**k):return None
    def output_edge(self,*a,**k):return None
    def retry_unconfirmed(self,*a,**k):return None


class _ActualModelView:
    """Native callback proxy; never a captured reference to a dirty brain."""
    def __init__(self,facade,port):self.facade=facade;self.port=port
    def _model(self):
        current=self.facade._clean_port()
        return current.controller.response_model if current is not None and current is self.port else None
    @property
    def generation(self):
        model=self._model();return model.generation if model is not None else -1
    @property
    def fits(self):
        model=self._model();return model.fits if model is not None else {}
    @property
    def pilot(self):
        model=self._model();return model.pilot if model is not None else None
    def observe_environment(self,at,temperature):
        model=self._model()
        if model is not None:return model.observe_environment(at,temperature)
    def output_edge(self,at,direction,output):
        # Even with no clean port, native data is journaled for future actual
        # replay. No callback is sent into the old source model.
        return self.facade._legacy_event('output_edge',at,direction,output)
    def retry_unconfirmed(self):
        model=self._model()
        if model is not None:return model.retry_unconfirmed()


def _proof_signature(controller):
    model=controller.response_model
    fit=model.fits.get(1)
    if not isinstance(fit,dict) or model._fit_untrusted(fit):return None
    if controller.kind=='humidity':
        if not model.mist_prediction_confident(fit):return None
        proof=fit.get('mist_prediction_proof',{})
        at=proof.get('validated_at')
        if not finite(at):return None
        return (model.generation,model._mist_fit_identity(fit),proof.get('kind'),at)
    if not fit.get('prediction_validated') or not finite(fit.get('fitted_at')):return None
    return (model.generation,fit.get('fitted_at'),fit.get('gain'),fit.get('validation_rmse'))


REFERENCE_KEYS=('gain','gain_standard_error','delay_s','tau_s','rmse','validation_rmse','drift_per_s','passive_drift_confirmed',
    'mist_net_untrusted','temperature_reference','temperature_scope_c','fitted_at','fixed_prior_kernel_lineage')


def _freeze_reference(controller,signature):
    """Frozen coefficients of an accepted proof. A read-only comparator: never installed, priced or renewed."""
    fit=controller.response_model.fits[1]
    row={key:copy.deepcopy(fit[key]) for key in REFERENCE_KEYS if key in fit}
    row.setdefault('drift_per_s',0.)
    row.update(signature=signature,regime_target=controller.target)
    return row


def _check_primary_decision(raw,version):
    # Validate the original published primary schema before exposing its
    # unchanged native contract. Normal learning-unavailable is valid.
    if (not isinstance(raw,dict) or raw.get('algorithm')!=version or type(raw.get('force_stop')) is not bool
            or type(raw.get('requested_direction')) is not int or raw['requested_direction'] not in (-1,0,1)
            or not all(finite(raw.get(k)) for k in ('demand','duty','predicted_pv','rate_per_s','integral','min_dwell_s','min_on_s'))
            or not -1.<=raw['demand']<=1. or not 0.<=raw['duty']<=1. or raw['min_dwell_s']<0.):
        raise AlgorithmFault('Original primary decision failed native schema')


def _bounded_clone(controller):
    # Per NEW qualified evidence only, at most once30s. Never per-frame copy.
    # No traversal of native owner objects; only the pure brain data graph.
    pending=[controller];seen=set();text_bytes=0
    while pending:
        value=pending.pop()
        if value is None or isinstance(value,(bool,int,float)):continue
        if id(value) in seen:continue
        seen.add(id(value))
        if len(seen)>20000:raise AlgorithmFault('Disposable pure probe state exceeds bounded graph')
        if isinstance(value,str):
            text_bytes+=len(value)
            if text_bytes>2*1024*1024:raise AlgorithmFault('Disposable pure probe text exceeds bound')
        elif isinstance(value,dict):pending.extend(value.keys());pending.extend(value.values())
        elif isinstance(value,(tuple,list,set,deque)):pending.extend(value)
        elif hasattr(value,'__dict__') and not callable(value):pending.append(vars(value))
        else:raise AlgorithmFault('Foreign object in pure probe state')
    return copy.deepcopy(controller)


def _apply_thermal_startup_context(controller,native,facts=None):
    """Host eligibility only; never a response certificate or pending debit."""
    scope=native.get('thermal_startup_scope')
    ready=native.get('thermal_startup_ready') is True
    if facts is not None:
        ready=bool(ready and isinstance(scope,tuple) and len(scope)==6
            and scope[0]==facts.session_id and scope[2]==facts.target_revision and scope[3]==facts.stop_revision)
    for key,value in dict(ready=ready,policy=native.get('thermal_startup_policy'),scope=scope,
            reason=native.get('thermal_startup_reason')).items():
        setattr(controller,'mist_native_thermal_startup_'+key,value)


class ActualObserver:
    def __init__(self,controller,*,configuration=None,reviewed_primary=False,source_sha256='',version=None):
        self.controller=controller;self.configuration=dict(configuration or {})
        for name,value in self.configuration.items():setattr(controller,name,copy.deepcopy(value))
        self.last_frame_key=None;self.context=None;self.last_event_at=None
        self.last_proof=_proof_signature(controller);self.evidence_sequence=-1;self.evidence_at=None
        self.evidence_id='';self.probed_signature=None;self.last_probe_at=float('-inf')
        self.last_proposal_key=None;self.allowed=False;self.events=set();self.event_order=deque()
        self.native_requests={};self.request_lineage={}
        self.actual_transition_ids=set()
        self.reviewed_primary=reviewed_primary;self.source_sha256=source_sha256;self.version=version
        self.native_context=dict(mode='hold',output_block_reason=None,evaluation_at=None)
        self.last_reference=None
        self.postfault_after=None;self.postfault_frames=deque(maxlen=1024);self.postfault_health=None
        self.postfault_used=set();self.postfault_profile_wanted=False
        self.reference_read=None;self.reference_sink=None
        self.engineering_read=None;self.engineering_health=None;self.engineering_authorized=False

    def arm_postfault(self,facts):
        """Recoverer only, after its replay: only what follows can show post-fault health."""
        self.postfault_after=(facts.sequence,facts.now);self._postfault_clear()

    def _note_clean_proof(self):
        """Only after a computation finished cleanly: what a later recovery may compare against."""
        if self.reference_sink is not None:self.reference_sink(_proof_signature(self.controller),self.controller)

    def code_health_only(self):
        """Recovered computation with no proof of its own: code health, not control quality."""
        return bool(self.postfault_after is not None and _proof_signature(self.controller) is None)

    def _usable_reference(self,facts):
        row=self.reference_read() if self.reference_read else None
        if (row is None or facts.target is None or row.get('regime_target') is None
                or abs(facts.target-row['regime_target'])>(5. if self.controller.kind=='temperature' else 10.)):return None
        return dict(row)

    def _postfault_clear(self):
        self.postfault_health=None;self.postfault_frames.clear();self.postfault_profile_wanted=False
        self.engineering_health=None

    def input_history_clean(self,*,permit_older=False,fit=None,direction=None):
        """Missing actual input forbids NEW authority from the affected window.

        Existing accepted endpoints before the missing interval are immutable.
        New authority needs a genuinely accepted endpoint beyond the existing
        maximum900s evidence horizon, not just the passage of wall clock time.
        """
        span=self.native_context.get('unrepresented_positive_span')
        if span is None:return True
        model=self.controller.response_model
        dependencies=[(d,f) for d,f in model.fits.items() if d in (-1,1)
            and isinstance(f,dict) and not model._fit_untrusted(f)]
        if fit is not None:
            owned=direction if direction in (-1,1) else 1
            dependencies=[(owned,fit)]+[(d,f) for d,f in dependencies if d!=owned]
        if not dependencies:return False
        for d,f in dependencies:
            proof=f.get('mist_prediction_proof') if isinstance(f,dict) else None
            at=(proof.get('validated_at') if isinstance(proof,dict) else None) if self.controller.kind=='humidity' and d>0 else (f.get('fitted_at') if isinstance(f,dict) else None)
            if not (finite(at) and (at>span[1]+900. or permit_older and at<span[0])):return False
        return True

    def _unreconciled_input(self,first,last):
        old=self.native_context.get('unrepresented_positive_span')
        self.native_context['unrepresented_positive_span']=(min(old[0],first),max(old[1],last)) if old else (first,last)

    def _target(self,facts):
        c=self.controller
        if c.target!=facts.target:
            c.reset(preserve_response=True);c.target=facts.target
            if facts.target is not None:c.response_model.set_regime(facts.target)
        self._context(facts)

    def _context(self,facts):
        if self.context!=facts.physical_context_id:
            self.context=facts.physical_context_id;self.evidence_sequence=-1;self.evidence_id=''
            self.evidence_at=None;self.probed_signature=None;self._postfault_clear()

    def _observe_proof(self,facts):
        signature=_proof_signature(self.controller)
        if signature!=self.last_proof:
            self.last_proof=signature
            if signature is not None:
                stamp=signature[-1] if self.controller.kind=='humidity' else signature[1]
                if finite(stamp) and 0.<=facts.now-stamp<=3.:
                    self.evidence_sequence=facts.sequence;self.evidence_at=stamp;self.evidence_id=repr(signature)

    def frame_output_current(self,facts):
        """A captured FE cannot override a later actual output event or model clock."""
        observation=self.controller.response_model.last_observation
        floor=self.native_context.get('observation_clock_floor')
        if finite(floor) and facts.now<floor:return False
        if observation is not None and observation[0]>facts.now:return False
        edge=getattr(self,'last_output_event',None)
        if edge is not None:
            at,direction,output=edge
            if at>facts.observed_at:return False
            if at==facts.observed_at and (direction!=facts.active_direction or abs(output-facts.output_fraction*100.)>1e-9):return False
        return True

    def _mark_late_output(self,event):
        m=self.controller.response_model;observation=m.last_observation
        end=max(event.at,self.last_event_at or event.at,observation[0] if observation else event.at)
        self._unreconciled_input(event.at,end)
        self.native_context['observation_clock_floor']=max(end,self.native_context.get('observation_clock_floor',end))
        if m.pilot is not None:m.pilot['identifiable']=False
        self.evidence_id='';self.evidence_sequence=-1;self.evidence_at=None;self.probed_signature=None
        self._postfault_clear()

    def _model_clock(self,now):
        """The real evaluation clock, never behind an actual event the model already holds."""
        c=self.controller;observation=c.response_model.last_observation
        return max([now]+[t for t in (c.last_time,observation[0] if observation else None) if finite(t)])

    def prepare(self,facts,allowed):
        facts.check();self._target(facts);self.allowed=bool(allowed)
        self.controller.response_model.observe_environment(facts.observed_at,facts.temperature)

    def sample_actual(self,facts,allowed):
        if self.last_frame_key==facts.key or not self.frame_output_current(facts):return
        self.prepare(facts,allowed);c=self.controller;m=c.response_model
        now=self._model_clock(facts.now);dt=0. if c.last_time is None else now-c.last_time
        if 0.<dt<=10.:
            bound=.5 if c.kind=='temperature' else 3.
            rate=c._clamp((facts.pv-c.last_pv)/dt,-bound,bound)
            c.slope+=-math.expm1(-dt/c.tuning.slope_tau_s)*(rate-c.slope)
        elif dt>10.:c.slope=0.
        c.last_time,c.last_pv=now,facts.pv
        m.sample(now,facts.pv,facts.active_direction,facts.output_fraction*100.,allowed)
        c._track_dry_power(now,facts.active_direction,facts.output_fraction*100.)
        if allowed:m.adapt_moisture_loss(now,c.slope,dt)
        self.last_frame_key=facts.key;self._observe_proof(facts);self._probe_if_needed(facts);self._note_clean_proof();self._postfault_observe(facts)
        self._engineering_probe(facts)

    def consume(self,event):
        if event.event_id in self.events:return False
        _validate_event(event)
        output_event=event.kind in ('transition','output_edge','unobserved_off','unobserved_output')
        observation=self.controller.response_model.last_observation
        if output_event and (self.last_event_at is not None and event.at<self.last_event_at
                or observation is not None and event.at<observation[0]):
            self._mark_late_output(event)
            if self.last_event_at is not None and event.at<self.last_event_at:return False
            event=replace(event,kind='unobserved_off' if event.direction==0 and event.output==0. else 'unobserved_output')
        if output_event:self.last_output_event=(event.at,event.direction,event.output)
        if event.kind in ('unobserved_off','unobserved_output') and self.last_event_at is not None and event.at<self.last_event_at:
            return False  # A late older OFF cannot close a later real ON.
        if event.kind not in ('receipt','frame') and self.last_event_at is not None and event.at<self.last_event_at:
            raise PhysicalFactsError('Actual event clock went backwards')
        self.events.add(event.event_id);self.event_order.append(event.event_id)
        if len(self.event_order)>4096:self.events.remove(self.event_order.popleft())
        if event.kind=='frame':self.allowed=event.allowed;return True
        if event.kind=='reset':
            preserve=dict(event.receipt).get('preserve_response') is True
            self.controller.reset(preserve_response=preserve)
            for name,value in self.configuration.items():setattr(self.controller,name,copy.deepcopy(value))
            self.last_frame_key=None;self.context=None;self.last_event_at=None
            self.last_output_event=None;self.native_context.pop('observation_clock_floor',None)
            self.last_proof=_proof_signature(self.controller);self.evidence_sequence=-1
            self.evidence_at=None;self.evidence_id='';self.probed_signature=None
            self._postfault_clear()
            if self.postfault_after is not None:self.postfault_after=(event.facts.sequence,event.at)
            if not preserve:self.native_requests.clear();self.request_lineage.clear()
            return True
        if event.kind=='unobserved_output':
            # Epoch-matched actual proxy edges can catch up without ANY PV/T
            # sample, full transition, fitter or synthetic clean collector.
            c=self.controller;m=c.response_model;request=event.request
            if (self.last_frame_key is None or self.last_frame_key[0]!=event.facts.session_id
                    or self.last_frame_key[2]!=request.target_revision):return False
            self.native_requests[request.request_id]=request
            if dict(event.receipt).get('transition') is True:
                if event.at!=request.enable_at:return False
                c.direction=event.direction;c.last_transition=event.at
                c.mist_active_dose_s=request.nominal_s;c.mist_active_execution_mode=request.mode
                c.mist_active_timing_context=request.context
                if event.direction>0 and request.request_id not in self.actual_transition_ids:
                    self.actual_transition_ids.add(request.request_id)
                    for state in (getattr(m,'mist_verification',None),getattr(m,'mist_acquisition_epoch',None)):
                        if isinstance(state,dict) and not state.get('closed'):state['attempts']+=1
                plan=getattr(c,'mist_admission_plan',None);service=getattr(m,'mist_feedback_service',None)
                for row in service.get('records',[]) if isinstance(service,dict) else ():
                    if (isinstance(plan,dict) and plan.get('raw_service') and row.get('enabled_at') is None
                            and row.get('reserved_at')==plan.get('at') and plan.get('generation')==m.generation
                            and plan.get('target')==c.target and plan.get('dose_s')==request.nominal_s):
                        row.update(enabled_at=event.at,whole=False)
            observation=m.last_observation
            if observation is not None and event.at<observation[0]:self._unreconciled_input(event.at,observation[0])
            if observation is None or event.at>=observation[0]:m.output_edge(event.at,event.direction,event.output)
            c._track_dry_power(event.at,event.direction,event.output)
            if m.pilot is not None:m.pilot['identifiable']=False
            self.evidence_id='';self.evidence_sequence=-1;self.evidence_at=None;self.probed_signature=None
            self._postfault_clear()
            self.last_event_at=event.at
            return True
        if event.kind=='unobserved_off':
            # Actual OFF needs no invented PV/T at its historical timestamp.
            # No full transition/fitter/receipt proof can run on stale context.
            c=self.controller;m=c.response_model
            if c.last_transition is not None and event.at<c.last_transition:return False
            observation=m.last_observation
            if observation is not None and event.at<observation[0]:self._unreconciled_input(event.at,observation[0])
            if observation is not None and event.at>=observation[0]:m.output_edge(event.at,0,0.)
            m.last_observation=None
            if m.pilot is not None:
                m.pilot['identifiable']=False
                if m.pilot.get('phase')=='pulse':m.pilot.update(phase='observe',off_time=event.at)
            enabled=c.last_transition
            indicated=getattr(m,'mist_indicated_feedback',None)
            for row in indicated.get('requests',[]) if isinstance(indicated,dict) else ():
                if row.get('enabled_at')==enabled and row.get('off_at') is None:
                    row['off_at']=event.at;row['power_only_closed']=True
            for row in getattr(m,'mist_commitments',[]):
                if row.get('enabled_at')==enabled:row['off_at']=event.at
            service=getattr(m,'mist_feedback_service',None)
            for row in service.get('records',[]) if isinstance(service,dict) else ():
                if not row.get('closed') and row.get('enabled_at')==enabled:
                    row.update(off_at=event.at,whole=False,observation_ready=False)
            bridge=getattr(m,'mist_context_bridge',None)
            for row in bridge.get('requests',[]) if isinstance(bridge,dict) else ():
                if row.get('enabled_at')==enabled:row['off_at']=event.at
            c._track_dry_power(event.at,0,0.)
            c.direction=0;c.last_transition=event.at
            c.mist_power_started_at=None;c.mist_active_dose_s=None
            c.mist_active_execution_mode=None;c.mist_active_timing_context=None
            c.mist_active_bridge_enabled=False;c.mist_active_service_enabled=False
            m.mist_active_request=None
            self.evidence_id='';self.evidence_sequence=-1;self.evidence_at=None;self.probed_signature=None
            self._postfault_clear()
            if event.request is not None:self.native_requests[event.request.request_id]=event.request
            self.last_event_at=event.at
            return True
        if event.request is not None:
            self.native_requests[event.request.request_id]=event.request
        self.prepare(event.facts,event.allowed);c=self.controller;m=c.response_model
        if event.kind=='receipt':
            c.receive_mist_timing_receipt(dict(event.receipt));return True
        self.last_event_at=event.at
        if c.last_pv is None:c.last_pv=event.facts.pv
        if event.kind=='transition':
            request=event.request
            owned=bool(request and request.source.startswith('primary') and self.last_proposal_key is not None
                and self.last_proposal_key[0]==request.session_id and self.last_proposal_key[2]==request.target_revision)
            if not owned and event.direction>0:
                c.mist_current_fit=False;c.mist_admission_plan=None
            if event.direction>0 and request is not None:
                self.actual_transition_ids.add(request.request_id)
                c.humidity_pulse_s=request.nominal_s;c.mist_requested_execution_mode=request.mode
                if request.startup_window_s is not None:c.mist_observed_startup_window_s=request.startup_window_s
            previous_enable=c.last_transition;generation=m.generation
            previous_direction=c.direction
            c.transition(event.direction,event.at,reported_output=event.output)
            if request is not None and event.direction==0 and previous_direction>0 and previous_enable is not None:
                # Explicit event/permission linkage. Never infer IDs by dose,
                # approximate timestamp, current fit or later expanded range.
                self.request_lineage[(previous_enable,event.at,generation)]=request.request_id
        else:
            m.output_edge(event.at,event.direction,event.output)
            c._track_dry_power(event.at,event.direction,event.output)
            if event.direction>0 and event.output>0. and getattr(c,'mist_power_started_at',None) is None:
                c.mist_power_started_at=event.at
                if event.request and event.request.startup_window_s is not None:
                    c.mist_observed_startup_window_s=event.request.startup_window_s
                c._record_mist_normal_onset()
        return True

    def convert(self,raw,facts,controller=None):
        c=controller or self.controller
        direction=raw.get('requested_direction')
        if type(direction) is not int or direction not in (-1,0,1):raise AlgorithmFault('Invalid original primary decision')
        if not direction:return Decision(status=str(raw.get('reason','observing')))
        if facts.active_direction:
            if direction!=facts.active_direction:return Decision(status='native_opposite_wait')
            return Decision(direction,float(raw['duty']),facts.active_nominal_s,facts.active_mode,
                            str(raw.get('reason','latched')),False)
        nominal=float(raw.get('min_on_s',c.minimum_on_s(direction)))
        mode=(getattr(c,'mist_requested_execution_mode',None) or ('SHORT' if nominal<1. else 'NORMAL')) if c.kind=='humidity' and direction>0 else 'NORMAL'
        matches=[limit for limit in facts.limits if limit.direction==direction and limit.mode==mode
            and limit.minimum_s<=nominal<=limit.maximum_s and limit.off_remaining_s<=0.]
        for limit in matches:
            exposure=nominal+limit.reserve_s
            cost=limit.pending_upper+limit.uncertainty+limit.response_upper_per_s*exposure
            engineering=bool(limit.engineering and (self.engineering_authorized or self.engineering_health)
                and direction*(facts.pv+self.controller.slope*limit.engineering_horizon_s-facts.target)<0.)
            if exposure<=limit.remaining_exposure_s and (engineering or not limit.engineering and cost<=direction*(facts.target-facts.pv)+limit.deviation_limit):
                return Decision(direction,float(raw['duty']),nominal,mode,str(raw.get('reason','primary')),True,cost,limit.provenance)
        return Decision(status='independent_bound_wait')

    def evaluate_once(self,controller,facts):
        # Preserve original primary call ordering: the native interlock observes
        # T before step, but step itself owns target reset/integral semantics.
        if facts.target is None:
            self.sample_actual(facts,False);return Decision(status='disabled')
        facts.check();self._context(facts)
        if not self.frame_output_current(facts):
            self.last_reference=None
            return Decision(status='native_frame_superseded')
        native=self.native_context
        external=native.get('external_pending_upper',0.)
        if external or hasattr(controller.response_model,'external_pending_upper'):
            controller.response_model.external_pending_upper=external
        controller.mist_native_wetting_s=native.get('rolling_wetting_s')
        _apply_thermal_startup_context(controller,native,facts)
        stamp=native.get('evaluation_at') if self.reviewed_primary else None
        stamp=facts.now if stamp is None else stamp
        if not finite(stamp) or not 0.<=facts.now-stamp<=3.:
            raise PhysicalFactsError('Native legacy evaluation timestamp is stale/invalid')
        stamp=self._model_clock(stamp)
        controller.response_model.observe_environment(stamp,facts.temperature)
        allocation=tuple((key,tuple(sorted(getattr(controller,key).items())) if key=='direction_credits'
            else getattr(controller,key)) for key in ('integral','credit','credit_direction','direction_credits')
            if hasattr(controller,key))
        raw=controller.step(now=stamp,pv=facts.pv,target=facts.target,
            active_direction=facts.active_direction,reported_output=facts.output_fraction*100.,
            mode=native['mode'],identification_allowed=self.allowed,output_block_reason=native['output_block_reason'])
        self.last_frame_key=facts.key;self.last_proposal_key=facts.key;self._observe_proof(facts)
        _check_primary_decision(raw,self.version)
        self._note_clean_proof();self._postfault_observe(facts)
        # This was a legitimate primary evaluation on actual facts, not a
        # shadow/hypothetical input. Its finite completed code path also serves
        # as the functional check for any genuinely accepted physical proof.
        signature,current=self._current(facts)
        if current:self.probed_signature=signature
        selected=(getattr(controller,'mist_selected_predictor',None)
                  if getattr(controller,'mist_current_fit',False) else None)
        direction=raw['requested_direction']
        if direction and (controller.kind=='temperature' or direction<0):
            selected=controller.response_model.fits.get(direction,{})
        engineering=None
        plan=getattr(controller,'mist_admission_plan',None)
        claimed=bool(controller.kind=='humidity' and direction>0 and isinstance(plan,dict)
            and plan.get('indicated_feedback'))
        admission=getattr(controller,'indicated_feedback_admission',None)
        if (self.reviewed_primary or self.engineering_authorized) and controller.kind=='humidity' and direction>0 and callable(admission):
            engineering=admission(stamp,facts.pv,facts.target)
            expected=(stamp,facts.pv,facts.target,controller.response_model.generation,
                getattr(controller,'mist_requested_execution_mode',None),controller._mist_quantum_s(),raw['min_on_s'])
            if (not isinstance(engineering,dict) or engineering.get('role')!='INDICATED_FEEDBACK_ENGINEERING_V1'
                    or tuple(engineering.get(k) for k in ('at','pv','target','generation','mode','q','dose_s'))!=expected
                    or not finite(engineering.get('exposure')) or engineering['exposure']<raw['min_on_s']):engineering=None
        if claimed and engineering is None:
            self.last_reference=None
            return Decision(status='indicated_binding_wait')
        # Missing-input quarantine governs NEW fitted authority, not the
        # original healthy source's unfitted negative feedback policy. No
        # recovered brain, NEW selected-fit authority or positive MIST borrows
        # it; an already-active far NORMAL may keep its original permission.
        raw_dry_continuation=bool(facts.active_direction==-1 and facts.active_mode=='NORMAL'
            and facts.output_fraction>0. and facts.pv-facts.target>controller.tuning.far_band
            and not raw['force_stop'])
        raw_dry=bool(self.reviewed_primary and self.postfault_after is None
            and controller.kind=='humidity' and direction<0
            and (raw_dry_continuation or raw.get('response_model') is None
                and (not selected or controller.response_model._fit_untrusted(selected))))
        reviewed=bool(raw_dry or (self.reviewed_primary or self.engineering_authorized and engineering is not None) and (engineering is not None or not direction or
            self.input_history_clean(permit_older=True,fit=selected,direction=direction)))
        if reviewed:
            mode=(getattr(controller,'mist_requested_execution_mode',None) or
                  ('SHORT' if raw['min_on_s']<1. else 'NORMAL')) if controller.kind=='humidity' and raw['requested_direction']>0 else 'NORMAL'
            fields=('algorithm','requested_direction','demand','duty','min_on_s','min_off_s','force_stop','reason',
                    'decision','overshoot_limit','preferred_off_s','min_dwell_s','effective_identification_allowed')
            plan=getattr(controller,'mist_admission_plan',None)
            upper=plan.get('allowed_upper',controller.tuning.overshoot_limit) if isinstance(plan,dict) else controller.tuning.overshoot_limit
            self.last_reference=PrimaryEvaluationReference(facts.key,self.source_sha256,id(controller),
                tuple((key,raw.get(key)) for key in fields),mode,allocation,upper,
                'INDICATED_FEEDBACK_ENGINEERING_V1' if engineering else ('ORIGINAL_REVIEWED_RAW_DRY_POLICY_NOT_FIT_AUTHORITY'
                    if raw_dry else 'ORIGINAL_REVIEWED_POLICY_NOT_DECISION_COST'),
                engineering['exposure'] if engineering else None)
            direction=0 if raw['force_stop'] else raw['requested_direction']
            nominal=(facts.active_nominal_s if facts.active_direction else raw['min_on_s']) if direction else 0.
            return Decision(direction,raw['duty'] if direction else 0.,nominal,
                facts.active_mode if facts.active_direction and direction else mode,str(raw.get('reason','primary')),
                bool(direction and not facts.active_direction),0.,'reviewed-primary-policy')
        self.last_reference=None
        return self.convert(raw,facts)

    def _facts_current(self,facts):
        token=facts.native_attestation
        attested=bool(token is not None and getattr(token,'schema',None)=='native-context-v1'
            and getattr(token,'session_id',None)==facts.session_id
            and getattr(token,'target_revision',None)==facts.target_revision
            and finite(getattr(token,'observed_at',None)) and 0.<=facts.now-token.observed_at<=3.
            and finite(getattr(token,'expires_at',None)) and facts.now<=token.expires_at)
        return bool(self.input_history_clean() and self.context==facts.physical_context_id
            and self.last_frame_key==facts.key and self.allowed and facts.target is not None and attested)

    def _frame_current(self,signature,facts):
        return bool(signature and signature==self.last_proof and self._facts_current(facts))

    def _current(self,facts):
        signature=_proof_signature(self.controller)
        current=bool(self._frame_current(signature,facts)
            and self.evidence_sequence>=0 and self.evidence_at is not None and 0.<=facts.now-self.evidence_at<=120.)
        return signature,current

    def _probe_if_needed(self,facts):
        # Called on the ordinary observation owner, NEVER by commit-time health.
        signature,current=self._current(facts);c=self.controller
        if (current and not facts.active_direction and facts.handoff_safe
                and signature!=self.probed_signature and facts.now-self.last_probe_at>=30.):
            self.last_probe_at=facts.now
            probe=_bounded_clone(c)
            try:
                raw=probe.step(now=self._model_clock(facts.now),pv=facts.pv,target=facts.target,
                    active_direction=facts.active_direction,reported_output=facts.output_fraction*100.,
                    identification_allowed=self.allowed)
                self.convert(raw,facts,probe)
            except (RuntimeError,AssertionError) as exc:
                if type(exc) not in (RuntimeError,AssertionError):raise
                raise AlgorithmFault('Discarded pure probe failed: '+str(exc)) from exc
            self.probed_signature=signature

    def _postfault_consistent(self,enable,off,settled,fit=None):
        """Observed block-mean change against the unchanged fit over ALL actual history.

        The band is the planner's own uncertainty plus the gain interval; possible onset can only
        have added water, so it widens the top alone. The signal must exceed the band, so stable
        PV can't pass. Nothing here writes to the fit, or uses its proof or NET timestamps.
        """
        c=self.controller;m=c.response_model;fit=m.fits.get(1) if fit is None else fit;frames=self.postfault_frames
        rows=[r for r in frames if enable-POSTFAULT_BASELINE_S<=r[0]<=settled+POSTFAULT_RESPONSE_S]
        base=[r for r in rows if r[0]<enable];late=[r for r in rows if r[0]>=settled]
        if (len(base)<POSTFAULT_MIN_FRAMES or len(late)<POSTFAULT_MIN_FRAMES or not all(r[3] for r in rows)
                or any(b[0]-a[0]>15. for a,b in zip(rows,rows[1:]))):return False
        if c.kind=='humidity' and (max(r[2] for r in rows)-min(r[2] for r in rows)>1.
                or any(abs(r[2]-fit.get('temperature_reference',float('inf')))>fit.get('temperature_scope_c',2.) for r in rows)
                or any(d<0 and p>0. and b>rows[0][0]-180. and a<rows[-1][0] for a,b,d,p,g in m.history)):return False
        if any(d>0 and p>0. and g!=m.generation for a,b,d,p,g in m.history):return False
        intervals=[(a,b,p) for a,b,d,p,g in m.history if d>0 and p>0.]
        if not any(enable<=a and b<=off for a,b,p in intervals):return False
        def mean(block,index):return sum(r[index] for r in block)/len(block)
        times=[r[0] for r in base+late];curve=m._mist_response_curve(times,intervals,fit)
        response=sum(curve[len(base):])/len(late)-sum(curve[:len(base)])/len(base)
        rmse=max(fit.get('rmse',0.),fit.get('validation_rmse',0.));se=fit.get('gain_standard_error',0.)
        band=max(.1,2.*rmse)+2.*se*abs(response)/fit['gain']
        drift=(fit.get('drift_per_s',0.) if fit.get('passive_drift_confirmed') and not fit.get('mist_net_untrusted') else 0.)
        predicted=response+drift*(mean(late,0)-mean(base,0));observed=mean(late,1)-mean(base,1)
        possible=sum(max(max(0.,r.first_positive_at-r.enable_at) if r.first_positive_at is not None else 0.,r.startup_window_s or 0.)
            for key,identifier in self.request_lineage.items() for r in (self.native_requests.get(identifier),)
            if r is not None and rows[0][0]-fit['delay_s']-2.*fit['tau_s']<=r.enable_at<=rows[-1][0])
        return bool(response>=max(.2,6.*fit.get('rmse',0.)) and response>band
            and predicted-band<=observed<=predicted+band+(fit['gain']+2.*se)*possible)

    def _postfault_probe(self,facts,reference=None):
        """A discarded clone must compute a valid decision and finite forecast on these facts."""
        self.last_probe_at=facts.now
        probe=_bounded_clone(self.controller)
        try:
            raw=probe.step(now=self._model_clock(facts.now),pv=facts.pv,target=facts.target,active_direction=facts.active_direction,
                reported_output=facts.output_fraction*100.,identification_allowed=self.allowed)
            _check_primary_decision(raw,self.version);self.convert(raw,facts,probe)
            model=probe.response_model
            return finite(model.forecast(facts.now,facts.pv,1,model_override=reference or model.fits.get(1)))
        except (RuntimeError,AssertionError) as exc:
            if type(exc) not in (RuntimeError,AssertionError):raise
            raise AlgorithmFault('Discarded post-fault probe failed: '+str(exc)) from exc

    def _postfault_observe(self,facts):
        """Health from real input after the fault matching the unchanged proof; never a renewal.

        Each record needs a request no earlier record used, so neither waiting nor stable PV
        earns one. Proof, NET, CF and validation timestamps stay exactly as accepted.
        """
        if self.postfault_after is None or facts.sequence<=self.postfault_after[0]:return
        frames=self.postfault_frames
        if not frames or facts.now>frames[-1][0]:frames.append((facts.now,facts.pv,facts.temperature,bool(self.allowed)))
        c=self.controller;m=c.response_model;fit=m.fits.get(1);signature=_proof_signature(c)
        record=self.postfault_health
        fresh=bool(record and 0.<=facts.now-record['at']<=POSTFAULT_HEALTH_S)
        reference=None
        if signature is None:
            # A brain with no proof of its own compares against the frozen coefficients. It gets none.
            reference=self._usable_reference(facts)
            if reference is None:
                self.postfault_profile_wanted=False;return
            fit=reference;signature=reference['signature']
        hold=fit['delay_s']+2.*fit['tau_s']
        due=[(off+hold,enable,off,identifier) for (enable,off,generation),identifier in self.request_lineage.items()
            if identifier not in self.postfault_used and enable>self.postfault_after[1] and generation==m.generation
            and identifier in self.native_requests and self.native_requests[identifier].session_id==facts.session_id
            and self.native_requests[identifier].target_revision==facts.target_revision]
        self.postfault_profile_wanted=bool(due or fresh)
        due=[row for row in due if facts.now>=row[0]+POSTFAULT_RESPONSE_S]
        if not due:return
        settled,enable,off,identifier=min(due)
        if (facts.now>settled+POSTFAULT_RESPONSE_S+POSTFAULT_HEALTH_S
                or not self._postfault_consistent(enable,off,settled,fit)):
            self.postfault_used.add(identifier);return
        if (facts.active_direction or not facts.handoff_safe
                or not (self._facts_current(facts) if reference else self._frame_current(signature,facts))
                or facts.now-self.last_probe_at<30.):return
        self.postfault_used.add(identifier)
        if self._postfault_probe(facts,reference):
            self.postfault_health=dict(signature=signature,comparator=reference is not None,sequence=facts.sequence,at=facts.now,context=facts.physical_context_id,
                target_revision=facts.target_revision,stop_revision=facts.stop_revision,evidence_id='postfault-actual:'+identifier)

    def _postfault_ready(self,signature,facts):
        r=self.postfault_health
        if r is None:return False
        if r['comparator']:
            row=self.reference_read() if self.reference_read else None
            anchored=bool(signature is None and row and row['signature']==r['signature'] and self._facts_current(facts))
        else:anchored=bool(r['signature']==signature and self._frame_current(signature,facts))
        return bool(anchored and r['context']==facts.physical_context_id
            and r['target_revision']==facts.target_revision and r['stop_revision']==facts.stop_revision
            and r['sequence']<=facts.sequence and 0.<=facts.now-r['at']<=POSTFAULT_HEALTH_S
            and not facts.stop_requested and not facts.active_direction and facts.handoff_safe
            # Code health never displaces a current independent quality scope.
            and not (r['comparator'] and facts.backup_qualified))

    @staticmethod
    def _native_token_current(facts):
        t=facts.native_attestation
        return bool(t is not None and getattr(t,'session_id',None)==facts.session_id
            and getattr(t,'target_revision',None)==facts.target_revision
            and finite(getattr(t,'observed_at',None)) and 0.<=facts.now-t.observed_at<=3.
            and finite(getattr(t,'expires_at',None)) and facts.now<=t.expires_at)

    def _engineering_probe(self,facts):
        # Actual native performance was earned for this exact source/scope.
        # A discarded computation only checks restored code; it never supplies
        # quality by itself, predicts fake input, or restores a point proof.
        if (self.postfault_after is None or not self.engineering_read or not self.allowed
                or facts.active_direction or not facts.handoff_safe or not self.frame_output_current(facts)
                or not self._native_token_current(facts)):
            return
        evidence=self.engineering_read(facts,self.postfault_after[1])
        if evidence is None:return
        if evidence['context'][5].upper()!=self.source_sha256.upper():return
        probe=_bounded_clone(self.controller)
        native=self.native_context
        probe.mist_native_wetting_s=native.get('rolling_wetting_s')
        _apply_thermal_startup_context(probe,native,facts)
        raw=probe.step(now=self._model_clock(facts.now),pv=facts.pv,target=facts.target,
            active_direction=facts.active_direction,reported_output=facts.output_fraction*100.,
            mode=native.get('mode','hold'),identification_allowed=self.allowed,
            output_block_reason=native.get('output_block_reason'))
        _check_primary_decision(raw,self.version)
        if raw['requested_direction'] and raw['requested_direction']*(facts.target-facts.pv)<=0.:return
        # Positive H must genuinely bind the existing indicated role. Near-goal
        # OFF is valid only alongside separately earned actual quality.
        if self.controller.kind=='humidity' and raw['requested_direction']>0:
            desc=probe.indicated_feedback_admission(facts.now,facts.pv,facts.target)
            if not isinstance(desc,dict) or desc.get('role')!='INDICATED_FEEDBACK_ENGINEERING_V1':return
        self.engineering_health=dict(evidence,checked_at=facts.now,sequence=facts.sequence)
        self.postfault_profile_wanted=True

    def health(self,facts):
        facts.check();signature,current=self._current(facts)
        eh=self.engineering_health
        if (eh and self.engineering_read and self.postfault_after is not None
                and self.frame_output_current(facts) and self.allowed
                and facts.target is not None and not facts.stop_requested and not facts.active_direction and facts.handoff_safe
                and self._native_token_current(facts)
                and eh['sequence']>self.postfault_after[0] and 0.<=facts.now-eh['checked_at']<=3.
                and self.engineering_read(facts,self.postfault_after[1]) is not None):
            return ShadowHealth(facts.key,facts.physical_context_id,eh['evidence_id'],eh['sequence'],
                True,True,checked_at=facts.now,expires_at=facts.now+3.)
        ready=bool(current and signature==self.probed_signature)
        if not ready and self._postfault_ready(signature,facts):
            r=self.postfault_health
            return ShadowHealth(facts.key,facts.physical_context_id,r['evidence_id'],r['sequence'],
                True,True,checked_at=facts.now,expires_at=facts.now+3.)
        return ShadowHealth(facts.key,facts.physical_context_id,self.evidence_id,self.evidence_sequence,
            ready,True,checked_at=facts.now,expires_at=facts.now+3.)


class D27BPrimaryFacade:
    """Stable native object, replaceable clean brain, native-owned actual journal."""
    native_managed_facade=True
    _CONFIG_FIELDS=frozenset(('mist_host_quantum_s','mist_host_startup_grace_s','mist_host_timed_capability',
        'heating_steady_off_s','humidifying_off_s','drying_off_s'))
    def __init__(self,kind,module,source_sha256,*,facts_provider,request_provider,
                 actual_replay_provider=None,configuration=None,migration_provider=None,initial_controller=None):
        self.kind=kind;self._module=module;self.source_sha256=source_sha256
        self._facts_provider=facts_provider;self._request_provider=request_provider
        self._configuration=dict(configuration or {});self._runtime=None
        self._migration_provider=migration_provider
        self._journal=deque();self._journal_revision=0;self._sink=_ModelSink()
        self._journal_ids=set();self._journal_last_edge_at=None
        self._replay_provider=actual_replay_provider or (lambda:tuple(self._journal))
        self._native_metadata={};self._last_diagnostics={}
        self._model_view=None;self._model_view_port=None
        self._engineering_owner=None
        self._request_enables={};self._active_request_id=None
        self._native_callbacks=deque();self._callback_errors=deque(maxlen=8)
        self._callback_gap=False;self._receipt_owners={}
        self._enable_owners={}
        self._external_pending_upper=0.
        self._unrepresented_positive_span=None
        self._proof_reference=None
        if initial_controller is not None:
            if (type(initial_controller) is not module.SoftwarePairController or initial_controller.kind!=kind
                    or type(initial_controller.response_model) is not module.ActuatorResponseModel
                    or initial_controller.last_time is not None or initial_controller.diagnostics):
                raise IntegrationError('Initial adoption requires exact freshly prepared, never-evaluated source brain')
        self._initial_port=self._new_port(module,controller=initial_controller,reviewed_primary=True,source_sha256=source_sha256)

    def _new_port(self,module,*,controller=None,reviewed_primary=False,source_sha256=None):
        controller=module.SoftwarePairController(self.kind) if controller is None else controller
        observer=ActualObserver(controller,configuration=self._configuration,reviewed_primary=reviewed_primary,
            source_sha256=source_sha256 or self.source_sha256,version=module.ALGORITHM_VERSION)
        observer.native_context['external_pending_upper']=self._external_pending_upper
        observer.native_context['unrepresented_positive_span']=self._unrepresented_positive_span
        observer.reference_read=lambda:self._proof_reference;observer.reference_sink=self._note_proof_reference
        if self._external_pending_upper:controller.response_model.external_pending_upper=self._external_pending_upper
        port=QuarantinePrimaryPort(controller,evaluate_once=observer.evaluate_once,
            observe_actual=lambda c,f:self._pure_observation(observer.sample_actual,f,observer.allowed),health=lambda c,f:observer.health(f))
        port.actual_observer=observer
        return port

    def _note_proof_reference(self,signature,controller):
        row=self._proof_reference;fit=controller.response_model.fits.get(1)
        if signature is not None:
            if row is None or row['signature']!=signature:self._proof_reference=_freeze_reference(controller,signature)
        elif row is not None and isinstance(fit,dict) and all(fit.get(k)==row.get(k) for k in ('fitted_at','gain','delay_s','tau_s')):
            self._proof_reference=None  # Its own clean brain rejected it: a genuine contradiction.

    def _pure_observation(self,call,*args):
        # Known D27B data/model operations ONLY. Native providers/writers and
        # Facts validation are outside this pure-computation classification.
        physical=(OSError,PhysicalFactsError)+(self._runtime.safety_exceptions if self._runtime else ())
        try:return call(*args)
        except physical:raise
        except (RuntimeError,AssertionError) as exc:
            if type(exc) not in (RuntimeError,AssertionError):raise
            raise AlgorithmFault(str(exc)) from exc

    @property
    def port(self):return self._initial_port
    def bind_runtime(self,runtime):self._runtime=runtime
    def _clean_port(self):
        port=self._runtime.primary if self._runtime else self._initial_port
        return None if port is None or self._runtime and self._runtime._is_quarantined(port) else port
    @property
    def source_controller(self):
        port=self._clean_port()
        if port is None:return None
        return port.controller
    @property
    def controller(self):return self.source_controller
    @property
    def quarantined(self):return self.source_controller is None
    @property
    def reviewed_policy_active(self):
        port=self._clean_port()
        if not port or not port.actual_observer.reviewed_primary:return False
        model=port.controller.response_model;fit=model.fits.get(1)
        return bool(self.kind!='humidity' or not model.mist_prediction_confident(fit)
                    or port.actual_observer.input_history_clean(permit_older=True,fit=fit))
    @property
    def response_model(self):
        port=self._clean_port()
        if port is not self._model_view_port or self._model_view is None:
            self._model_view_port=port;self._model_view=_ActualModelView(self,port)
        return self._model_view
    @property
    def diagnostics(self):return self.source_controller.diagnostics if self.source_controller else self._last_diagnostics
    @diagnostics.setter
    def diagnostics(self,value):
        if self.source_controller:self.source_controller.diagnostics=value
        self._last_diagnostics=dict(value)
    def health_probe(self,port,facts):
        return port.actual_observer.health(facts)
    def represented_positive_intervals(self,observed_at=None):
        """Bookkeeping coverage ONLY; native must retain the full actual ledger.

        No gain/permission/proof is transferred. The native owner subtracts
        only exact time/fraction coverage, pricing every remaining observed
        or uncertain portion externally. Dirty/malformed coverage is empty.
        """
        port=self._clean_port()
        if port is None:return ()
        rows=port.controller.response_model.history
        if not isinstance(rows,list) or len(rows)>4096:return ()
        out=[]
        for row in rows:
            if (not isinstance(row,(tuple,list)) or len(row)!=5
                    or not all(finite(v) for v in (row[0],row[1],row[3]))
                    or row[1]<row[0] or row[2] not in (-1,0,1) or not 0.<=row[3]<=1.):return ()
            if row[2]==1 and row[3]>0.:out.append((row[0],row[1],row[3]))
        observation=port.controller.response_model.last_observation
        if observed_at is not None:
            if not finite(observed_at):raise PhysicalFactsError('Invalid coverage receipt timestamp')
            if observation is not None:
                if (not isinstance(observation,tuple) or len(observation)!=4
                        or not all(finite(v) for v in (observation[0],observation[2]))
                        or type(observation[1]) is not int or observation[1] not in (-1,0,1)
                        or not 0.<=observation[2]<=1.):return ()
                at,direction,power,generation=observation
                if direction==1 and power>0. and 0.<observed_at-at<=10.:
                    out.append((at,observed_at,power))
        return tuple(out)
    def represented_pending_upper(self,now,intervals,*,possible=False):
        """SAME-query additive unknown charge, never an authority/certificate.

        Known/NET-discountable and shared process pools deliberately return0:
        those cannot pay for independent native16 water without registration.
        External pending itself is excluded to avoid circular subtraction.
        """
        if (not finite(now) or not isinstance(intervals,tuple) or len(intervals)>4096
                or type(possible) is not bool):raise PhysicalFactsError('Invalid native pricing query')
        last=None
        for row in intervals:
            if (not isinstance(row,tuple) or len(row)!=3 or not all(finite(v) for v in row)
                    or not row[0]<row[1]<=now or not 0.<row[2]<=1.
                    or last is not None and row[0]<last):raise PhysicalFactsError('Overlapping/invalid native pricing interval')
            last=row[1]
        port=self._clean_port()
        if port is None:return tuple(0. for row in intervals)
        c=port.controller;m=c.response_model;tail=()
        observation=m.last_observation
        stamp=port.actual_observer.native_context.get('evaluation_at') if port.actual_observer.reviewed_primary else None
        if stamp is not None and (not finite(stamp) or not 0.<=now-stamp<=3.):
            raise PhysicalFactsError('Invalid native pricing evaluation stamp')
        stamp=now if stamp is None else min(now,stamp)
        if observation is not None:
            if (not isinstance(observation,tuple) or len(observation)!=4
                    or not all(finite(v) for v in (observation[0],observation[2]))
                    or type(observation[1]) is not int or observation[1] not in (-1,0,1)
                    or not 0.<=observation[2]<=1.):return tuple(0. for row in intervals)
            at,direction,power,generation=observation
            if direction==1 and power>0. and 0.<stamp-at<=10.:tail=((at,stamp,direction,power,generation),)
        claims=[]
        m._mist_pending_envelopes(now,m.fits.get(1),additive_attribution=claims,history_tail=tail)
        result=[];kind='possible' if possible else 'actual'
        for first,last,power in intervals:
            value=0.
            for label,a,b,p,gain,delay,tau in claims:
                lo,hi=max(first,a),min(last,b)
                if label==kind and hi>lo:
                    value+=gain*min(power,p)*max(0.,hi-lo-m._effect(max(0.,now-lo),delay,tau,hi-lo))
            result.append(value)
        return tuple(result)
    def set_native_context(self,*,mode,output_block_reason,identification_allowed,evaluation_at=None,
                           external_pending_upper=0.,unrepresented_positive_span=None,rolling_wetting_s=None,
                           thermal_startup_ready=False,thermal_startup_policy=None,
                           thermal_startup_scope=None,thermal_startup_reason=None):
        if mode not in ('hold','single') or output_block_reason not in (None,'device_ceiling','not_responding'):
            raise PhysicalFactsError('Invalid original native control context')
        if not finite(external_pending_upper) or external_pending_upper<0.:
            raise PhysicalFactsError('Invalid external native pending upper')
        if rolling_wetting_s is not None and (not finite(rolling_wetting_s) or rolling_wetting_s<0.):
            raise PhysicalFactsError('Invalid native rolling wetting exposure')
        if (type(thermal_startup_ready) is not bool
                or thermal_startup_policy is not None and not isinstance(thermal_startup_policy,str)
                or thermal_startup_reason is not None and not isinstance(thermal_startup_reason,str)
                or thermal_startup_scope is not None and (not isinstance(thermal_startup_scope,tuple)
                    or len(thermal_startup_scope)!=6)
                or thermal_startup_ready and (thermal_startup_policy!='both_temperature_channels_target_band_1p5C_60s_v1'
                    or thermal_startup_scope is None)):
            raise PhysicalFactsError('Invalid native thermal startup eligibility')
        if unrepresented_positive_span is not None:
            if (not isinstance(unrepresented_positive_span,tuple) or len(unrepresented_positive_span)!=2
                    or not all(finite(v) for v in unrepresented_positive_span)
                    or unrepresented_positive_span[0]>unrepresented_positive_span[1]):
                raise PhysicalFactsError('Invalid missing actual input span')
            old=self._unrepresented_positive_span
            self._unrepresented_positive_span=(min(old[0],unrepresented_positive_span[0]),
                max(old[1],unrepresented_positive_span[1])) if old else unrepresented_positive_span
        self._external_pending_upper=external_pending_upper
        port=self._clean_port()
        if port:
            port.actual_observer.native_context=dict(mode=mode,output_block_reason=output_block_reason,
                evaluation_at=evaluation_at,external_pending_upper=external_pending_upper,
                unrepresented_positive_span=self._unrepresented_positive_span,rolling_wetting_s=rolling_wetting_s,
                thermal_startup_ready=thermal_startup_ready,thermal_startup_policy=thermal_startup_policy,
                thermal_startup_scope=thermal_startup_scope,thermal_startup_reason=thermal_startup_reason)
            port.actual_observer.allowed=bool(identification_allowed)
            owner=getattr(self,'_engineering_owner',None)
            port.actual_observer.engineering_read=owner.primary_quality if owner is not None else None
            model=port.controller.response_model
            _apply_thermal_startup_context(port.controller,port.actual_observer.native_context)
            if external_pending_upper or hasattr(model,'external_pending_upper'):
                model.external_pending_upper=external_pending_upper

    def configure_feedback_timing(self,options):
        """Validate the whole pure configuration update before changing any brain."""
        ranges={'heating_steady_off_s':(5.,60.),'humidifying_off_s':(5.,120.),'drying_off_s':(10.,300.)}
        if not isinstance(options,dict) or any(key not in ranges for key in options):
            raise ValueError('Unknown feedback timing option')
        normalized={}
        for key,value in options.items():
            low,high=ranges[key]
            if not finite(value) or not low<=value<=high:
                raise ValueError(f'{key} must be a finite number from {low:g} to {high:g} seconds')
            normalized[key]=float(value)
        port=self._clean_port()
        self._configuration.update(normalized)
        if port is not None:
            port.actual_observer.configuration.update(normalized)
            for key,value in normalized.items():setattr(port.controller,key,value)
        return dict(normalized)
    def primary_evaluation_reference(self,evaluation,facts):
        port=self._clean_port()
        if port is None or evaluation.owner is not port or evaluation.engine!='primary':return None
        reference=port.actual_observer.last_reference
        if (reference is None or reference.facts_key!=facts.key or evaluation is not self._runtime.pending
                or reference.brain_identity!=id(port.controller) or reference.source_sha256!=self.source_sha256):return None
        return reference
    def defer_primary_allocation(self,reference):
        port=self._clean_port()
        if (port is None or not port.actual_observer.reviewed_primary
                or port.actual_observer.last_reference is not reference
                or reference.brain_identity!=id(port.controller)):
            return False  # NEVER restore a dirty instance or physical ledger.
        for key,value in reference.allocation_before:
            setattr(port.controller,key,dict(value) if key=='direction_credits' else value)
        return True
    def finish_enable_deferred(self,now,pv):
        if self.source_controller is not None:
            self.source_controller.last_time,self.source_controller.last_pv=now,pv
    def authorize_reviewed_failback(self,evaluation,facts):
        port=self._clean_port()
        if (port is None or self._runtime.mode!='primary' or evaluation.owner is not port
                or evaluation.failback_proof is None or self._runtime.last_committed_key!=facts.key):return False
        health=port.actual_observer.health(facts)  # Read-only; native commit already succeeded.
        if (not health.quality_ready or health.evidence_sequence<=self._runtime.last_fault_sequence
                or health.evidence_id!=evaluation.failback_proof.evidence_id
                or (port.actual_observer.code_health_only() and not port.actual_observer.engineering_health)):
            return False  # Pure code health alone stays under native admission.
        if port.actual_observer.engineering_health:
            port.actual_observer.engineering_authorized=True
            # Qualified source-policy restoration, explicitly approved by root.
            # No old coefficients, CF/NET, proof, lease or budget is installed.
            port.actual_observer.reviewed_primary=True
            port.actual_observer.last_reference=None
            return True  # Same trusted source policy; not a point-certificate grant.
        port.actual_observer.reviewed_primary=True;port.actual_observer.last_reference=None
        return True
    def authorize_recovered_primary(self,evaluation,facts):
        """A recovered brain's reviewed policy, only with a proof of its own and after the runtime's probation.

        A brain with code health alone keeps running under native admission, which holds any current
        independent scope. That is not a restored quality, and recovery_quality says so.
        """
        port=self._clean_port();runtime=self._runtime
        if (port is None or runtime is None or runtime.mode!='primary' or evaluation.owner is not port or evaluation.engine!='primary'
                or evaluation.failback_proof is not None or runtime.last_committed_key!=facts.key
                or port.actual_observer.reviewed_primary or port.actual_observer.postfault_after is None
                or port.actual_observer.code_health_only()
                or runtime._failure_burden(facts) or facts.active_direction or not facts.handoff_safe):return False
        health=port.actual_observer.health(facts)
        if not health.quality_ready or health.evidence_sequence<=runtime.last_fault_sequence:return False
        port.actual_observer.reviewed_primary=True;port.actual_observer.last_reference=None
        return True

    def recovery_quality(self):
        """Reported distinctly from engine mode: a primary label alone isn't restored quality."""
        port=self._clean_port()
        if port is None:return 'no_clean_brain'
        observer=port.actual_observer
        if observer.postfault_after is None:return 'not_recovering'
        if observer.engineering_authorized:return 'engineering_quality_restored_no_point_proof'
        if observer.code_health_only():return 'code_health_only_native_admission' 
        return 'own_proof_reviewed' if observer.reviewed_primary else 'own_proof_native_admission'

    def admission_snapshot(self,facts):
        """Read-only scalar proof reference, before imperative evaluation.

        This does not fill Facts.limits or import the brain's physical budget.
        Native validation/registry owns compatibility and conservative pricing.
        """
        facts.check();c=self.source_controller
        if c is None or c.kind!='humidity':return ()
        model=c.response_model;fit=model.fits.get(1)
        if (not model.mist_prediction_confident(fit)
                or not self._clean_port().actual_observer.input_history_clean(permit_older=True,fit=fit)):return ()
        references=[];proof=fit['mist_prediction_proof']
        port=self._clean_port();observer=port.actual_observer
        for mode in ('SHORT','TIMED_LONG','NORMAL'):
            context=c._mist_timing_context(mode)
            domain=model.mist_execution_domain(fit,mode,context)
            if domain is None:continue
            rows=[]
            for row in fit.get('mist_execution_proof',{}).get('requests',[]):
                key=(row.get('enabled_at'),row.get('off_at'),row.get('generation'))
                native_id=observer.request_lineage.get(key)
                if (not native_id or not row.get('complete') or row.get('mode')!=mode
                        or tuple(row.get('context',()))!=tuple(context)):continue
                native=observer.native_requests.get(native_id)
                if native is None or native.session_id!=facts.session_id:continue
                rows.append((native_id,row['enabled_at'],row['off_at'],row['generation'],row['planned_s'],
                    row['executed_request_s'],row.get('observed_positive_s',0.),row.get('observed_span_s',0.),
                    row.get('possible_onset_upper_s',0.),row['timing_bound_s'],mode,tuple(context)))
            if not rows:continue
            minimum=min(row[5] if mode=='NORMAL' else row[4] for row in rows)
            maximum=max(row[5]+row[9] for row in rows)
            references.append(AdmissionReference(self.source_sha256,facts.session_id,facts.target_revision,
                facts.physical_context_id,model.generation,model._mist_fit_identity(fit),str(proof['kind']),
                proof['validated_at'],mode,context,minimum,maximum,
                fit['gain']+2.*fit.get('gain_standard_error',0.),fit['delay_s'],fit['tau_s'],
                fit.get('temperature_reference'),tuple(fit.get('operating_pv_range',())),
                proof.get('training_end',fit.get('training_end',float('-inf'))),
                tuple(row[0] for row in rows),tuple(rows)))
        return tuple(references)
    def _actual_events(self):
        # Bare native FE history lacks historic target/allowed/request context.
        # It is NOT silently relabeled as exact private qualification state.
        external=tuple(self._replay_provider())[-4096:]
        if external and all(isinstance(row,ActualEvent) for row in external):return external
        return tuple(self._journal)
    def recoverer(self,facts,last_fault):
        if not facts.handoff_safe or facts.active_direction:return None
        port=self._new_port(self._module)
        for event in self._actual_events():
            if event.facts.session_id!=facts.session_id or event.at<facts.now-900.:continue
            self._pure_observation(port.actual_observer.consume,event)
            if event.kind=='frame':self._pure_observation(port.actual_observer.sample_actual,event.facts,event.allowed)
        port.actual_observer.arm_postfault(facts)
        return port

    def consume_actual(self,event_id,facts,*,event_kind,at,direction,reported_output,
                       request_id=None,receipt=None,request=None,identification_allowed=False):
        if request_id is not None and request is not None and request_id!=request.request_id:
            raise PhysicalFactsError('Actual event/request identity mismatch')
        kind='frame' if event_kind=='sample' else event_kind
        event=ActualEvent(str(event_id),facts,kind,float(at),direction,float(reported_output),
                          bool(identification_allowed),request,_receipt_snapshot(receipt))
        _validate_event(event)
        if event.event_id in self._journal_ids:return False
        if kind in ('transition','output_edge'):
            if self._journal_last_edge_at is not None and event.at<self._journal_last_edge_at:
                # Preserve the actual late event as power-only contaminated
                # evidence. It cannot close a later real ON or rewind the model.
                event=replace(event,kind='unobserved_off' if direction==0 and reported_output==0. else 'unobserved_output')
                kind=event.kind
            else:self._journal_last_edge_at=event.at
        if not self._journal or self._journal[-1].event_id!=event.event_id:
            self._journal.append(event);self._journal_ids.add(event.event_id);self._journal_revision+=1
        while self._journal and (len(self._journal)>4096 or self._journal[0].at<facts.now-900.):
            self._journal_ids.discard(self._journal.popleft().event_id)
        port=self._clean_port()
        if port is None:return False
        try:
            if self._runtime:
                result=self._runtime._call(self._pure_observation,port.actual_observer.consume,event)
                if kind=='frame' and self._runtime.mode=='backup':
                    self._runtime._call(self._pure_observation,port.actual_observer.sample_actual,facts,bool(identification_allowed))
            else:result=self._pure_observation(port.actual_observer.consume,event)
            span=port.actual_observer.native_context.get('unrepresented_positive_span')
            if span is not None:
                old=self._unrepresented_positive_span
                self._unrepresented_positive_span=(min(old[0],span[0]),max(old[1],span[1])) if old else span
            return result
        except AlgorithmFault as exc:
            if self._runtime:self._runtime._fault(facts,exc)
            return False  # Backup/native physical owner remains available.

    def frame_output_current(self,facts):
        port=self._clean_port()
        return port is None or port.actual_observer.frame_output_current(facts)

    def accept_frame_output(self,facts):
        """Output this FE is first to show: its native receipt is the actual input edge.

        A model already positive, or already holding a newer event, takes nothing from
        this frame. Input no frame or edge represented stays missing and fully priced.
        """
        port=self._clean_port();direction=facts.active_direction
        if port is None or not self.frame_output_current(facts) or not direction or facts.output_fraction<=0.:return False
        observation=port.controller.response_model.last_observation
        newest=self._journal_last_edge_at
        if (observation is not None and (observation[0]>facts.observed_at or observation[1]==direction and observation[2]>0.)
                or newest is not None and newest>facts.observed_at):return False
        if direction>0 and self._native_metadata.get('mist_power_started_at') is None:
            self._native_metadata['mist_power_started_at']=facts.observed_at
        return self.consume_actual(repr((facts.session_id,'frame_edge',facts.sequence)),facts,event_kind='output_edge',
            at=facts.observed_at,direction=direction,reported_output=facts.output_fraction*100.,
            request=self._request(facts.observed_at,direction,None,facts))

    def drain_actual_callbacks(self,facts):
        """Normal native owner ONLY. Physical OFF never waits for this work."""
        facts.check();pending=[]
        for unused in range(min(4096,len(self._native_callbacks))):
            try:pending.append(self._native_callbacks.popleft())
            except IndexError:break
        for kind,at,direction,output,receipt,expected,payload in pending:
            port=self._clean_port()
            if kind=='reset':
                self.consume_actual('native-reset-'+str(self._journal_revision),facts,event_kind='reset',
                    at=facts.now,direction=0,reported_output=0.,receipt={'preserve_response':bool(payload.get('preserve_response',False))})
                continue
            if not finite(at) or abs(at-facts.observed_at)>3.:
                self._callback_gap=True
                if finite(at) and kind in ('transition','output_edge') and direction!=0:
                    request=self._request(at,direction,receipt,facts)
                    if request is not None and expected is not None and expected() is port:
                        self.consume_actual(repr((facts.session_id,'unobserved_output',kind,at,direction,output)),facts,
                            event_kind='unobserved_output',at=at,direction=direction,reported_output=output,
                            request=request,receipt={'transition':kind=='transition'})
                if finite(at) and kind=='transition' and direction==0 and output==0.:
                    # Current Facts carry receipt/session metadata ONLY here;
                    # the event explicitly supplies no historical PV/T sample.
                    self.consume_actual(repr((facts.session_id,'unobserved_off',at)),facts,
                        event_kind='unobserved_off',at=at,direction=0,reported_output=0.)
                    self._active_request_id=None
                continue
            if kind=='receipt' and (expected is None or expected() is not port):
                self._callback_errors.append('stale_source_receipt');continue
            request=self._request(at,direction,receipt,facts)
            if kind=='receipt' and request is None:continue
            if kind=='transition' and direction and request is not None:
                self._active_request_id=request.request_id
                if port is not None:self._receipt_owners[request.request_id]=weakref.ref(port)
            self.consume_actual(repr((facts.session_id,kind,at,direction,output)),facts,
                event_kind=kind,at=at,direction=direction,reported_output=output,receipt=receipt,
                request=request,identification_allowed=False)
            if kind=='transition' and not direction:self._active_request_id=None
        if self._callback_gap:
            port=self._clean_port()
            if port is not None:
                # Missing contextual observations cannot become a clean fit or
                # an invented constant-output bridge. Native oldU stays intact.
                model=port.controller.response_model;model.last_observation=None
                if model.pilot is not None:model.pilot['identifiable']=False
                port.actual_observer.evidence_id='';port.actual_observer.evidence_sequence=-1
                port.actual_observer._postfault_clear()
            self._callback_gap=False

    def _request(self,at,direction,receipt,facts):
        rows=tuple(self._request_provider())
        channel=(2 if self.kind=='temperature' else 4) if direction>0 else (1 if self.kind=='temperature' else 3)
        candidates=[row for row in rows if row.get('session_id')==facts.session_id
            and row.get('target_revision')==facts.target_revision and (direction==0 or row.get('channel')==channel)
            and finite(row.get('issued_at')) and row['issued_at']<=at]
        if receipt is not None:
            candidates=[row for row in candidates if finite(row.get('enabled_returned_at'))
                and row['enabled_returned_at']==receipt.get('enable_at')]
        elif direction==0 and self._active_request_id:
            candidates=[row for row in candidates if row.get('permission_id')==self._active_request_id]
        if not candidates:return None
        row=max(candidates,key=lambda r:r['issued_at']);enabled=row.get('enabled_returned_at')
        if not finite(enabled):return None
        context=tuple(row.get('execution_context') or ())
        if not context:
            controller=self.source_controller
            if controller is not None and self.kind=='humidity':context=controller._mist_timing_context(row['mode'])
        return ActualRequest(row['permission_id'],row['session_id'],row['target_revision'],row['issued_at'],
            enabled,row['nominal_s'],row['mode'],context,row['original_reserved_s'],row.get('source','unknown'),
            row.get('first_positive_at'),row.get('confirmed_off_at'),row.get('startup_window_s'))

    def _legacy_event(self,kind,at,direction,output,receipt=None,allowed=False):
        # May run on native Stop/deadline worker AFTER profile invalidation.
        # No Facts/model/fitter access; append data only, never obstruct OFF.
        try:
            port=self._clean_port();expected=weakref.ref(port) if port is not None else None
            if kind=='transition':
                self._native_metadata['direction']=direction;self._native_metadata['last_transition']=at
                decision=self._native_metadata.get('decision')
                if direction>0 and decision is not None:
                    mode=decision.mode;q=self._configuration.get('mist_host_quantum_s',1.)
                    grace=self._configuration.get('mist_host_startup_grace_s',5.)
                    self._native_metadata['mist_active_dose_s']=decision.nominal_s
                    self._native_metadata['mist_active_execution_mode']=mode
                    self._native_metadata['mist_active_timing_context']=(q,grace)+(('mist-bounded-v1',) if mode=='TIMED_LONG' else ())
                    self._native_metadata['mist_power_started_at']=at if output>0. else None
                    self._enable_owners[(at,decision.nominal_s,mode)]=expected
            if kind=='output_edge' and direction>0 and output>0. and self._native_metadata.get('mist_power_started_at') is None:
                self._native_metadata['mist_power_started_at']=at
            data=None
            if receipt is not None:
                # Small immutable primitive receipt snapshot, never a borrowed
                # mutable dictionary or a model/callback object.
                if not isinstance(receipt,dict) or len(receipt)>40:raise ValueError('receipt shape')
                data={}
                for key,value in receipt.items():
                    if not isinstance(key,str) or len(key)>80:raise ValueError('receipt key')
                    if isinstance(value,(tuple,list)):
                        if len(value)>8 or not all(v is None or isinstance(v,(str,bool)) or finite(v) for v in value):raise ValueError('receipt context')
                        value=tuple(value)
                    elif not (value is None or isinstance(value,(str,bool)) or finite(value)):raise ValueError('receipt value')
                    if isinstance(value,str) and len(value)>256:raise ValueError('receipt text')
                    data[key]=value
                mode='TIMED_LONG' if data.get('kind')=='mist_bounded_deadline_completion' else 'SHORT'
                expected=self._enable_owners.get((data.get('enable_at'),data.get('requested_s'),mode))
            if len(self._native_callbacks)>=4096:self._native_callbacks.popleft();self._callback_gap=True
            self._native_callbacks.append((kind,at,direction,output,data,expected,None))
            self._journal_revision+=1
            return True  # Queued data, not prediction/receipt acceptance.
        except Exception:
            self._callback_errors.append('callback_data_unavailable');self._callback_gap=True
            return False  # No exception from optional learning can delay OFF.

    def transition(self,direction,now,*,reported_output=None):
        return self._legacy_event('transition',now,direction,0. if reported_output is None else reported_output)
    def receive_mist_timing_receipt(self,receipt):
        return self._legacy_event('receipt',receipt.get('confirmed_off_at',0.),0,0.,receipt)
    def observe_idle(self,now,pv,identification_allowed=True):
        facts=self._facts_provider()
        port=self._clean_port()
        if facts is not None and port is not None and not self.quarantined:
            facts.check()
            if pv!=facts.pv or not finite(now) or not 0.<=facts.now-now<=3.:
                raise PhysicalFactsError('Legacy idle stamp/PV lacks current native facts')
            if not self.frame_output_current(facts):return False
            port.actual_observer.prepare(facts,identification_allowed)
            if port.actual_observer.reviewed_primary:
                # The real post-FE clock, as evaluation uses. A pre-FE stamp could rewind
                # an actual edge; Facts.now and its readback receipt stay as they are.
                self._pure_observation(port.controller.observe_idle,port.actual_observer._model_clock(facts.now),pv,identification_allowed)
            else:port.actual_observer.sample_actual(facts,identification_allowed)
    def step(self,**kwargs):raise IntegrationError('Managed facade must use native runtime evaluate/commit')
    def reset(self,**kwargs):
        # Native Stop resets occur BEFORE physical OFF writes. Queue the pure
        # reset instead; native Stop latches prevent every new permission.
        self._native_callbacks.append(('reset',None,0,0.,None,None,dict(kwargs)))
        self._journal_revision+=1
    def change_feedback_sensor(self,*args):
        if self.source_controller:self.source_controller.change_feedback_sensor(*args)
    def minimum_on_s(self,*args):
        if 'decision' in self._native_metadata:return self._native_metadata['decision'].nominal_s
        return self.source_controller.minimum_on_s(*args) if self.source_controller else 0.
    def minimum_off_s(self,*args):
        return self.source_controller.minimum_off_s(*args) if self.source_controller else 5.
    def bind_decision(self,decision,facts):
        self._native_metadata['decision']=decision
        self._native_metadata['mist_requested_execution_mode']=decision.mode
    def set_native_decision(self,decision):
        self._native_metadata['decision']=decision
        self._native_metadata['mist_requested_execution_mode']=decision.mode

    def prepare_source(self,module,source_sha256):
        if not isinstance(source_sha256,str) or len(source_sha256)!=64:raise IntegrationError('Exact source identity required')
        if self._native_callbacks:raise IntegrationError('Native owner must drain actual callbacks before source staging')
        old_port=self._clean_port();healthy=bool(old_port and self.reviewed_policy_active)
        if healthy:
            if self._migration_provider is None:raise IntegrationError('Reviewed healthy migration requires native migrate_controller')
            migrated=self._migration_provider(old_port.controller,module)
            port=self._new_port(module,controller=migrated,reviewed_primary=True,source_sha256=source_sha256)
            port.actual_observer.native_requests=dict(old_port.actual_observer.native_requests)
            port.actual_observer.request_lineage=dict(old_port.actual_observer.request_lineage)
        else:
            port=self._new_port(module,source_sha256=source_sha256)
            events=self._actual_events()
            if events:
                actual=self._facts_provider()
                if actual is None or actual.active_direction or not actual.handoff_safe:
                    raise IntegrationError('Historical untrusted replay requires owned all-OFF idle')
            for event in events:
                self._pure_observation(port.actual_observer.consume,event)
                if event.kind=='frame':self._pure_observation(port.actual_observer.sample_actual,event.facts,event.allowed)
        revision=self._journal_revision
        def recoverer(facts,last_fault):
            if not facts.handoff_safe or facts.active_direction:return None
            fresh=self._new_port(module)
            for event in self._actual_events():
                if event.facts.session_id==facts.session_id and event.at>=facts.now-900.:
                    self._pure_observation(fresh.actual_observer.consume,event)
                    if event.kind=='frame':self._pure_observation(fresh.actual_observer.sample_actual,event.facts,event.allowed)
            fresh.actual_observer.arm_postfault(facts)
            return fresh
        return StagedSource(module,source_sha256,port.controller,port,recoverer,self.health_probe,
                            revision,self.source_sha256,weakref.ref(old_port) if old_port else None,healthy)
    def validate_install(self,staged):
        return bool(isinstance(staged,StagedSource) and staged.journal_revision==self._journal_revision
            and staged.previous_source_sha256==self.source_sha256
            and (staged.previous_port_ref() if staged.previous_port_ref else None) is self._clean_port()
            and staged.controller.__class__ is staged.module.SoftwarePairController
            and not (self._runtime and self._runtime._is_quarantined(staged.port)))
    def commit_source(self,staged):
        # Caller already validated ALL pairs under native writer/Stop lock.
        self._module=staged.module;self.source_sha256=staged.source_sha256;self._initial_port=staged.port

    def __getattr__(self,name):
        if name.startswith('_'):raise AttributeError(name)
        if name in self._native_metadata:return self._native_metadata[name]
        controller=self.source_controller
        if controller is not None:return getattr(controller,name)
        if name=='tuning':return self._module.TUNING[self.kind]
        raise AttributeError(name)

    def __setattr__(self,name,value):
        if name.startswith('_') or name in ('kind','source_sha256') or '_initial_port' not in self.__dict__:
            object.__setattr__(self,name,value);return
        descriptor=getattr(type(self),name,None)
        if isinstance(descriptor,property):
            object.__setattr__(self,name,value);return
        if name in self._CONFIG_FIELDS:
            self._configuration[name]=copy.deepcopy(value)
            port=self._clean_port()
            if port is not None:port.actual_observer.configuration[name]=copy.deepcopy(value)
        controller=self.source_controller
        if controller is not None and (name in controller.__dict__ or name in self._CONFIG_FIELDS):
            setattr(controller,name,value)
        else:self._native_metadata[name]=value
