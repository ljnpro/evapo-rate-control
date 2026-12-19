"""Independent bounded feedback candidate. No primary controller/model imports.

Facts and admission ceilings belong to the host, not this engine. This module
neither operates hardware nor creates a calibration/response certificate.
"""
from dataclasses import dataclass, replace
import math


class PhysicalFactsError(RuntimeError):
    """Required physical facts invalid: never an algorithm-fallback trigger."""


def finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


@dataclass(frozen=True)
class DoseLimit:
    direction: int
    mode: str
    minimum_s: float
    maximum_s: float
    reserve_s: float
    response_upper_per_s: float
    pending_upper: float
    uncertainty: float
    deviation_limit: float
    remaining_exposure_s: float
    off_remaining_s: float = 0.
    continuous: bool = False
    # Identifies the independently checked bound; never a primary cf flag.
    provenance: str = "generic"
    attestation_revision: int | None = None
    # Host hard ordinary OFF floor, distinct from currently remaining rest.
    minimum_off_s: float = 0.
    # Separate indicated-tracking policy. These are NOT response certificates.
    engineering: bool = False
    engineering_maximum_duty: float = .2
    engineering_horizon_s: float = 90.
    reported_pending_upper: float | None = None

    def check(self):
        if (type(self.engineering) is not bool or self.engineering and
                (not self.provenance.startswith('engineering:')
                 or not finite(self.engineering_maximum_duty) or not 0.<self.engineering_maximum_duty<=1.
                 or not finite(self.engineering_horizon_s) or self.engineering_horizon_s<0.)):
            raise PhysicalFactsError('Invalid distinct engineering admission')
        values = (self.minimum_s, self.maximum_s, self.reserve_s, self.response_upper_per_s,
                  self.pending_upper, self.uncertainty, self.deviation_limit,
                  self.remaining_exposure_s, self.off_remaining_s, self.minimum_off_s)
        if (self.direction not in (-1, 1) or type(self.direction) is not int
                or self.mode not in ("SHORT", "TIMED_LONG", "NORMAL")
                or not all(finite(x) and x >= 0. for x in values)
                or self.minimum_s <= 0. or self.maximum_s < self.minimum_s
                or self.response_upper_per_s <= 0. or not self.provenance
                or self.continuous and self.mode != "NORMAL"):
            raise PhysicalFactsError("Invalid host admission ceiling")


@dataclass(frozen=True)
class NativeAdmissionLease:
    schema:str
    issue_id:str
    session_id:str
    target_revision:int
    stop_revision:int
    profile_digest:str
    direction:int
    mode:str
    provenance:str
    original_exposure_s:float
    remaining_exposure_s:float
    expires_at:float

    def check(self):
        if (self.schema!='native-issued-admission-v1'
                or any(not isinstance(v,str) or not v for v in (self.issue_id,self.session_id,self.profile_digest,self.provenance))
                or type(self.target_revision) is not int or type(self.stop_revision) is not int
                or type(self.direction) is not int or self.direction not in (-1,1)
                or self.mode not in ('SHORT','TIMED_LONG','NORMAL') or not self.provenance.startswith(('native:','engineering:'))
                or not all(finite(v) for v in (self.original_exposure_s,self.remaining_exposure_s,self.expires_at))
                or not 0.<=self.remaining_exposure_s<=self.original_exposure_s or self.original_exposure_s<=0.):
            raise PhysicalFactsError('Malformed native issued-admission lease')


@dataclass(frozen=True)
class Facts:
    session_id: str
    sequence: int
    now: float
    observed_at: float
    target_revision: int
    stop_revision: int
    pv: float
    target: float | None
    temperature: float
    active_direction: int = 0
    output_fraction: float = 0.
    outputs_known: bool = True
    required_sensors_valid: bool = True
    physical_profile_valid: bool = True
    stop_requested: bool = False
    limits: tuple = ()
    active_mode: str = "NORMAL"
    active_nominal_s: float = 0.
    active_deadline: float | None = None
    active_reserved_remaining_s: float = 0.
    feedback_interval_s: float = 1.
    physical_context_id: str = ""
    # Host must qualify backup quality/context separately before automatic use.
    backup_qualified: bool = False
    handoff_safe: bool = False
    # NativeContextToken may be carried here; this code never refreshes it.
    native_attestation: object = None
    active_admission: object = None

    @property
    def key(self):
        return self.session_id, self.sequence, self.target_revision, self.stop_revision

    def check(self, maximum_age=3.):
        if self.active_admission is not None:
            lease=self.active_admission
            if not isinstance(lease,NativeAdmissionLease):raise PhysicalFactsError('Typed native lease required')
            lease.check()
            if (not self.active_direction or lease.session_id!=self.session_id
                    or lease.target_revision!=self.target_revision or lease.stop_revision!=self.stop_revision
                    or lease.direction!=self.active_direction or lease.mode!=self.active_mode):
                raise PhysicalFactsError('Native lease does not own the active output')
        if (not self.session_id or type(self.sequence) is not int or self.sequence < 0
                or type(self.target_revision) is not int or type(self.stop_revision) is not int
                or not all(finite(x) for x in (self.now, self.observed_at, self.pv, self.temperature, self.output_fraction))
                or self.target is not None and not finite(self.target)
                or not 0. <= self.now-self.observed_at <= maximum_age
                or type(self.active_direction) is not int or self.active_direction not in (-1, 0, 1)
                or not 0. <= self.output_fraction <= 1.
                or not self.outputs_known or not self.required_sensors_valid or not self.physical_profile_valid
                or not isinstance(self.limits, tuple)
                or not finite(self.active_reserved_remaining_s) or self.active_reserved_remaining_s < 0.
                or not finite(self.feedback_interval_s) or self.feedback_interval_s <= 0.):
            raise PhysicalFactsError("Invalid/stale required physical facts")
        for limit in self.limits:
            if not isinstance(limit, DoseLimit):
                raise PhysicalFactsError("Admission ceilings must be immutable DoseLimit values")
            limit.check()
        if self.active_direction and (self.active_mode not in ("SHORT", "TIMED_LONG", "NORMAL")
                or not finite(self.active_nominal_s) or self.active_nominal_s <= 0.
                or self.active_deadline is not None and not finite(self.active_deadline)):
            raise PhysicalFactsError("Invalid active-dose identity")


@dataclass(frozen=True)
class Decision:
    direction: int = 0
    duty: float = 0.
    nominal_s: float = 0.
    mode: str = "NORMAL"
    status: str = "observing"
    new_permission: bool = False
    cost_upper: float = 0.
    limit_provenance: str = ""


@dataclass(frozen=True)
class FeedbackConfig:
    # These are engineering policy inputs, not sensor accuracy or learned gain.
    band: float
    error_scale: float
    proportional: float = .65
    integral_per_s: float = .012
    integral_limit: float = .8
    maximum_duty: float = .95
    trend_horizon_s: float = 3.
    trend_tau_s: float = 5.
    nominal_off_s: float = 5.

    def __post_init__(self):
        values = tuple(vars(self).values())
        if (not all(finite(x) and x >= 0. for x in values) or self.band <= 0.
                or self.error_scale <= 0. or not 0. < self.maximum_duty <= 1.
                or self.trend_tau_s <= 0. or self.nominal_off_s <= 0.):
            raise ValueError("Invalid feedback configuration")


@dataclass(frozen=True)
class FeedbackState:
    sequence: int = -1
    last_time: float | None = None
    last_pv: float | None = None
    target_revision: int = -1
    integral: float = 0.
    credit: float = 0.
    credit_direction: int = 0
    rate: float = 0.


@dataclass(frozen=True)
class Proposal:
    facts_key: tuple
    decision: Decision
    next_state: FeedbackState
    observation_state: FeedbackState


class BackupController:
    """PI/duty relay with actual-output antiwindup and host-owned hard bounds.

    No free-gain/NET fitter, primary controller alias, hypothesis replay or
    predicted-input learning. `propose` is side-effect-free and O(1) per limit.
    Unknown conservative bounds can make a quantum infeasible: report that
    honestly; high-quality near-target tracking is not asserted in that scope.
    """
    atomic_proposals = True
    name = "independent-bounded-feedback-v1"

    def __init__(self, config):
        self.config = config
        self.state = FeedbackState()

    @staticmethod
    def _limit_current(limit, facts):
        if limit.provenance == "generic":
            return True
        lease=facts.active_admission
        if (facts.active_direction and isinstance(lease,NativeAdmissionLease)
                and lease.session_id==facts.session_id and lease.target_revision==facts.target_revision
                and lease.stop_revision==facts.stop_revision and lease.direction==facts.active_direction==limit.direction
                and lease.mode==facts.active_mode==limit.mode and lease.provenance==limit.provenance
                and lease.remaining_exposure_s>0. and facts.now<lease.expires_at):
            return True  # SAME already-paid native issue only; never a new ON/failback token.
        token = facts.native_attestation
        return bool(token is not None and getattr(token, 'schema', None) == 'native-context-v1'
            and getattr(token, 'session_id', None) == facts.session_id
            and getattr(token, 'revision', None) == limit.attestation_revision
            and getattr(token, 'target_revision', None) == facts.target_revision
            and finite(getattr(token, 'expires_at', None)) and facts.now <= token.expires_at
            and finite(getattr(token, 'observed_at', None)) and 0. <= facts.now-token.observed_at <= 3.)

    def propose(self, facts):
        facts.check()
        s, c = self.state, self.config
        if facts.sequence <= s.sequence:
            raise ValueError("Feedback facts did not advance")
        dt = min(5., max(0., facts.now-s.last_time)) if s.last_time is not None else 0.
        same_target = facts.target_revision == s.target_revision
        rate = s.rate
        if s.last_pv is not None and dt > 0. and facts.now-s.last_time <= 5.:
            alpha = -math.expm1(-dt/c.trend_tau_s)
            rate += alpha*((facts.pv-s.last_pv)/dt-rate)
        else:
            rate = 0.
        observation = replace(s, sequence=facts.sequence, last_time=facts.now, last_pv=facts.pv,
                              target_revision=facts.target_revision, rate=rate)
        if facts.stop_requested or facts.target is None:
            return Proposal(facts.key, Decision(status="operator_stop" if facts.stop_requested else "disabled"),
                            replace(observation, integral=0., credit=0., credit_direction=0), observation)
        integral = s.integral if same_target else 0.
        credit = s.credit if same_target else 0.
        error = facts.target-facts.pv
        predicted_error = error-rate*c.trend_horizon_s
        normalized = max(-2., min(2., predicted_error/c.error_scale))
        wanted_integral = max(-c.integral_limit, min(c.integral_limit,
                               integral+c.integral_per_s*normalized*dt))
        effort = c.proportional*normalized+wanted_integral
        if abs(effort) > c.maximum_duty and effort*normalized > 0.:
            wanted_integral = integral
            effort = c.proportional*normalized+integral
        effort = max(-c.maximum_duty, min(c.maximum_duty, effort))
        direction = 1 if effort > 0. else -1 if effort < 0. else 0
        if abs(error) <= c.band or direction*error <= 0.:
            return Proposal(facts.key, Decision(status="in_band"),
                            replace(observation, integral=integral, credit=0., credit_direction=0), observation)
        if facts.active_direction:
            # Preserve original timed identity; no new timer/permission or
            # extension. Host remains authoritative for due OFF and Stop.
            keep = direction == facts.active_direction
            if facts.active_deadline is not None and facts.now >= facts.active_deadline:
                keep = False
            matching = [limit for limit in facts.limits if limit.direction == facts.active_direction
                        and limit.mode == facts.active_mode and self._limit_current(limit, facts)]
            safe_future = False
            for limit in matching:
                future = facts.feedback_interval_s+limit.reserve_s
                if facts.active_deadline is not None:
                    future = max(0., facts.active_deadline-facts.now)+limit.reserve_s
                rise = max(0., facts.active_direction*rate)*c.trend_horizon_s
                cost = limit.pending_upper+limit.uncertainty+limit.response_upper_per_s*future+rise
                # Equivalent deadline-minus-now and nominal-minus-elapsed
                # arithmetic differ by clock ULPs. Bound numerical subtraction
                # error only (capped1us), never clip the full priced future.
                rounding = min(1e-6,4.*math.ulp(max(1.,abs(facts.now),abs(facts.active_deadline or 0.))))
                if limit.engineering:
                    coast = facts.active_direction*(facts.pv+rate*limit.engineering_horizon_s-facts.target)>=-c.band
                    safe_future |= bool(not coast and future>0. and future<=facts.active_reserved_remaining_s+rounding)
                    continue
                safe_future |= bool(future > 0. and future <= facts.active_reserved_remaining_s+rounding
                    and cost <= facts.active_direction*error+limit.deviation_limit)
            keep &= safe_future
            decision = Decision(facts.active_direction if keep else 0, abs(effort) if keep else 0.,
                facts.active_nominal_s if keep else 0., facts.active_mode,
                "latched_feedback" if keep else "coast", False)
            return Proposal(facts.key, decision, replace(observation, integral=wanted_integral, credit=0.), observation)
        options = []
        for limit in facts.limits:
            if (limit.direction != direction or limit.off_remaining_s > 0.
                    or not self._limit_current(limit, facts)):
                continue
            rise = max(0., direction*rate)*c.trend_horizon_s
            if limit.engineering:
                if direction*(facts.pv+rate*limit.engineering_horizon_s-facts.target)>=-c.band:
                    continue
                duty=min(abs(effort),limit.engineering_maximum_duty)
                cycle_off=max(c.nominal_off_s,limit.minimum_off_s)
                needed=max(0.,cycle_off*duty/max(.01,1.-duty)-limit.reserve_s)
                nominal=min(limit.maximum_s,limit.remaining_exposure_s-limit.reserve_s,max(limit.minimum_s,needed))
                if nominal<limit.minimum_s:continue
                # Full exposure remains paid/recorded; cost_upper is bookkeeping
                # at generic16, NOT an asserted endpoint headroom certificate.
                options.append((nominal,16.*(nominal+limit.reserve_s),limit))
                continue
            room = direction*error+limit.deviation_limit-limit.pending_upper-limit.uncertainty-rise
            exposure = min(limit.remaining_exposure_s, room/limit.response_upper_per_s)
            affordable = min(limit.maximum_s, exposure-limit.reserve_s)
            if affordable < limit.minimum_s:
                continue
            duty = abs(effort)
            cycle_off = max(c.nominal_off_s,limit.minimum_off_s)
            # ONE duty realization: pulse duration followed by native hardOFF.
            # Price/schedule the full reserved exposure, not nominal alone.
            needed = max(0.,cycle_off*duty/max(.01, 1.-duty)-limit.reserve_s)
            nominal = min(affordable, max(limit.minimum_s, needed))
            # Do not round a minimum into a correction worse than doing OFF.
            upper = limit.response_upper_per_s*(nominal+limit.reserve_s)
            if needed < limit.minimum_s and abs(error-upper*direction) >= abs(error):
                continue
            cost = limit.pending_upper+limit.uncertainty+upper+rise
            if cost > direction*error+limit.deviation_limit+1e-9:
                continue
            options.append((nominal, cost, limit))
        if not options:
            return Proposal(facts.key, Decision(status="bounded_wait"),
                            replace(observation, integral=integral, credit=0.), observation)
        nominal, cost, limit = max(options, key=lambda x:(x[0], -x[1]))
        cycle_off = max(c.nominal_off_s,limit.minimum_off_s)
        # Minimum rounding needs extra OFF beyond the hardOFF already present
        # in duration PWM. Applying a SECOND full nominal/duty wait would halve
        # ordinary unsaturated duty. Upper reserved ON remains fully charged.
        duty=min(abs(effort),limit.engineering_maximum_duty) if limit.engineering else abs(effort)
        needed = max(0.,cycle_off*duty/max(.01,1.-duty)-limit.reserve_s)
        extra_credit = (max(0.,(nominal+limit.reserve_s)*(1.-duty)-cycle_off*duty)
                        if needed < limit.minimum_s else 0.)
        credit = 0. if s.credit_direction != direction else credit
        credit = min(extra_credit, max(0., credit+duty*dt))
        ready = credit >= extra_credit
        decision = Decision(direction if ready else 0, duty, nominal if ready else 0.,
                            limit.mode, "feedback" if ready else "duty_wait", ready, cost,
                            limit.provenance)
        next_state = replace(observation, integral=wanted_integral, credit=0. if ready else credit,
                             credit_direction=direction)
        return Proposal(facts.key, decision, next_state, observation)

    def commit(self, proposal, *, actuated=True):
        if not isinstance(proposal, Proposal) or proposal.next_state.sequence <= self.state.sequence:
            raise ValueError("Stale or incompatible feedback proposal")
        self.state = proposal.next_state if actuated else proposal.observation_state

    def observe(self, facts):
        """Advance ACTUAL observations only; do not commit hypothetical demand."""
        proposal = self.propose(facts)
        self.commit(proposal, actuated=False)
        return proposal
