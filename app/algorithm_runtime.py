"""Pure proposal arbitration candidate; NOT wired to the live/native host.

The legacy imperative SoftwarePairController.step is not an atomic port. A
caller must supply an explicit propose/commit/actual-only-observe adapter before
using this runtime. Physical checks, ledger commits and I/O stay in the host.
"""
from dataclasses import dataclass
import weakref
from backup_control import Decision, Facts, PhysicalFactsError, finite


class AlgorithmFault(RuntimeError):
    """Typed pure evaluation/schema fault only; never a serial/sensor fault."""


class IntegrationError(RuntimeError):
    pass


@dataclass(frozen=True)
class RuntimePolicy:
    failures_before_backup: int = 2
    recovery_interval_s: float = 5.
    minimum_backup_s: float = 30.
    healthy_shadow_frames: int = 5
    healthy_shadow_span_s: float = 5.
    failback_cooldown_s: float = 60.

    def __post_init__(self):
        if (type(self.failures_before_backup) is not int or self.failures_before_backup < 2
                or type(self.healthy_shadow_frames) is not int or self.healthy_shadow_frames < 2
                or not all(finite(x) and x >= 0. for x in (self.recovery_interval_s,
                    self.minimum_backup_s, self.healthy_shadow_span_s, self.failback_cooldown_s))):
            raise ValueError("Invalid runtime policy")


@dataclass(frozen=True)
class ShadowHealth:
    facts_key: tuple
    physical_context_id: str
    evidence_id: str
    evidence_sequence: int
    quality_ready: bool
    # Port must evaluate ACTUAL measured/output facts, never proposed outputs.
    actual_observations_only: bool = True
    checked_at: float | None = None
    expires_at: float | None = None


@dataclass(frozen=True)
class Evaluation:
    facts_key: tuple
    engine: str
    decision: Decision
    proposal: object = None
    owner: object = None
    context_binding: tuple = ()
    failback_proof: object = None


@dataclass(frozen=True)
class FailbackReadiness:
    context_binding: tuple
    proof: ShadowHealth


@dataclass(frozen=True)
class ImperativeProposal:
    facts_key: tuple
    decision: Decision


class QuarantinePrimaryPort:
    """One imperative evaluation, with NO claim of rollback or atomicity.

    `evaluate_once(controller, facts)` must perform pure algorithm work only
    and return Decision. Physical callbacks, permissions, deadlines and costs
    belong exclusively to an independent host ledger. On any typed fault the
    runtime retires this WHOLE port/controller. `observe_actual` must not call
    ordinary step or learn from proposed outputs. No snapshot is restored.
    """
    quarantine_on_fault = True
    host_ledger_authoritative = True

    def __init__(self, controller, *, evaluate_once, observe_actual, health):
        if not all(callable(x) for x in (evaluate_once, observe_actual, health)):
            raise IntegrationError("Explicit pure evaluation/actual observation/health hooks required")
        self.controller = controller
        self._evaluate_once, self._observe_actual, self._health = evaluate_once, observe_actual, health
        self._pending = None
        self._last_sequence = -1

    def propose(self, facts, *, safety_exceptions=()):
        if self._pending is not None and self._pending.facts_key == facts.key:
            return self._pending
        if facts.sequence <= self._last_sequence:
            raise AlgorithmFault("Imperative frame did not advance")
        # Mark BEFORE execution: a caller must not replay a partially evaluated
        # step even outside AlgorithmRuntime after an exception.
        self._last_sequence = facts.sequence
        physical = (OSError,PhysicalFactsError)+tuple(safety_exceptions)
        try:
            decision = self._evaluate_once(self.controller, facts)
        except physical:
            raise  # Native/domain exclusions win, including caller exclusions.
        except (RuntimeError,AssertionError) as exc:
            if type(exc) not in (RuntimeError,AssertionError):
                raise  # No arbitrary native/domain RuntimeError subclasses.
            raise AlgorithmFault(str(exc)) from exc
        validate_decision(decision)
        self._pending = ImperativeProposal(facts.key, decision)
        return self._pending

    def commit(self, proposal, *, actuated=True):
        if proposal is not self._pending:
            raise AlgorithmFault("Imperative proposal was superseded/already committed")
        self._pending = None  # Physical permission is consumed by HOST, not here.

    def observe(self, facts):
        if facts.sequence <= self._last_sequence:
            raise AlgorithmFault("Shadow observations did not advance")
        self._last_sequence = facts.sequence
        self._observe_actual(self.controller, facts)
        return self.health(facts)

    def health(self, facts):
        return self._health(self.controller, facts)  # Read-only current proof.


def validate_decision(decision):
    if (not isinstance(decision, Decision) or type(decision.direction) is not int
            or decision.direction not in (-1, 0, 1) or type(decision.new_permission) is not bool
            or not all(finite(x) and x >= 0. for x in (decision.duty, decision.nominal_s, decision.cost_upper))
            or decision.duty > 1. or decision.mode not in ('SHORT', 'TIMED_LONG', 'NORMAL')
            or decision.direction and decision.nominal_s <= 0.
            or decision.new_permission and decision.direction == 0):
        raise AlgorithmFault("Invalid pure algorithm proposal")


class AlgorithmRuntime:
    """Auto-heal first; rare qualified backup; evidence-gated healthy failback.

    No physical-history rollback, file access, hardware access, model cloning,
    permission reset or per-frame deepcopy. Unavailable learning is a normal
    valid primary decision and cannot trigger degradation.
    """
    def __init__(self, primary, backup, *, recoverer=None, health_probe=None, policy=None, safety_exceptions=()):
        self._check_port(primary)
        self._check_port(backup)
        self.primary, self.backup, self.recoverer = primary, backup, recoverer
        self.health_probe = health_probe
        self.policy = policy or RuntimePolicy()
        self.safety_exceptions = (OSError, PhysicalFactsError)+tuple(safety_exceptions)
        self.mode = 'primary'
        self.session_id = None
        self.total_algorithm_faults = 0
        self.consecutive_faults = 0
        self.backup_entries = 0
        self.failbacks = 0
        self.last_fault = None
        self.last_fault_sequence = -1
        self.last_recovery_at = float('-inf')
        self.backup_since = None
        self.last_failback_at = float('-inf')
        self.quarantined = None
        self._quarantined_ports = weakref.WeakValueDictionary()
        self._strong_quarantine = {}
        self.backup_faulted = False
        self.shadow_frames = 0
        self.shadow_since = None
        self.shadow_context = None
        self.failback_ready = False
        self.pending = None
        self.last_committed_key = None
        self.unhealed_faults = 0
        self.fault_context = None
        self.recovery_good_since = None
        self.recovery_good_frames = 0
        self.recovery_probation_authorized = False

    @staticmethod
    def _check_port(port):
        boundary=(getattr(port, 'atomic_proposals', False) is True
            or getattr(port, 'quarantine_on_fault', False) is True and getattr(port, 'host_ledger_authoritative', False) is True)
        if (not boundary
                or not callable(getattr(port, 'propose', None)) or not callable(getattr(port, 'commit', None))):
            raise IntegrationError("Explicit atomic or host-ledger/quarantine propose/commit port required; bare legacy step is unsafe")

    def _call(self, call, *args, **kwargs):
        try:
            return call(*args, **kwargs)
        except self.safety_exceptions:
            raise
        except (AlgorithmFault, ArithmeticError, LookupError, TypeError, ValueError, AttributeError) as exc:
            raise AlgorithmFault(str(exc)) from exc
        # Unknown RuntimeError/InterlockFault/interrupts are deliberately not caught.

    def _propose(self, port, facts):
        if isinstance(port,QuarantinePrimaryPort):
            proposal = self._call(port.propose,facts,safety_exceptions=self.safety_exceptions)
        else:
            proposal = self._call(port.propose, facts)
        if getattr(proposal, 'facts_key', None) != facts.key:
            raise AlgorithmFault("Proposal refers to a different physical frame")
        validate_decision(getattr(proposal, 'decision', None))
        if proposal.decision.new_permission and facts.active_direction:
            raise AlgorithmFault("New permission while an actual dose is active")
        if proposal.decision.direction and not facts.active_direction and not proposal.decision.new_permission:
            raise AlgorithmFault("Inactive nonzero proposal omitted new physical permission")
        return proposal

    @staticmethod
    def _context(facts):
        token=facts.native_attestation
        return (facts.session_id,facts.target_revision,facts.stop_revision,facts.physical_context_id,
                getattr(token,'session_id',None),getattr(token,'profile_digest',None))

    @classmethod
    def _binding(cls,facts):
        # Refreshed verification of the SAME physical profile need not reset
        # actual-only shadow progress. Every proposed commit still binds the
        # precise token revision; no token change is silently committed.
        return cls._context(facts)+(getattr(facts.native_attestation,'revision',None),)

    def _pack(self,facts,engine,decision,proposal=None,owner=None,failback_proof=None):
        return Evaluation(facts.key,engine,decision,proposal,owner,self._binding(facts),failback_proof)

    def _retire(self,port):
        if port is None:return
        # A new adapter around the SAME partially evaluated brain is not a
        # clean recovery. Preserve the underlying identity independently of
        # wrapper lifetime; no rollback/retry through an alias.
        roots=(port,port.controller) if isinstance(port,QuarantinePrimaryPort) else (port,)
        for root in roots:
            try:self._quarantined_ports[id(root)]=root
            except TypeError:self._strong_quarantine[id(root)]=root

    def _is_quarantined(self,port):
        roots=(port,port.controller) if isinstance(port,QuarantinePrimaryPort) else (port,)
        return any(self._quarantined_ports.get(id(root)) is root
                   or self._strong_quarantine.get(id(root)) is root for root in roots)

    def _healthy(self,facts,health):
        return bool(isinstance(health,ShadowHealth) and health.facts_key==facts.key
            and health.actual_observations_only and health.quality_ready and health.evidence_id
            and facts.physical_context_id and health.physical_context_id==facts.physical_context_id
            and self.last_fault_sequence<health.evidence_sequence<=facts.sequence
            and finite(health.checked_at) and 0.<=facts.now-health.checked_at<=3.
            and finite(health.expires_at) and facts.now<=health.expires_at)

    def _current_failback_health(self,facts):
        ready=self.failback_ready
        if (not isinstance(ready,FailbackReadiness) or ready.context_binding!=self._context(facts)
                or not self.primary or not self.health_probe or facts.active_direction or not facts.handoff_safe):return None
        health=self._call(self.health_probe,self.primary,facts)
        if not self._healthy(facts,health) or health.evidence_sequence<ready.proof.evidence_sequence:return None
        return health

    @staticmethod
    def _fault_scope(facts):
        # Optional token refresh/expiry is not a new physical/source context.
        return facts.session_id,facts.target_revision,facts.stop_revision,facts.physical_context_id

    def _failure_burden(self,facts):
        recurring=self.unhealed_faults if self.fault_context==self._fault_scope(facts) else 0
        return max(self.consecutive_faults,recurring)

    def _recurrence_due(self,facts):
        return bool(self.fault_context==self._fault_scope(facts)
            and self.unhealed_faults>=self.policy.failures_before_backup
            and not self.recovery_probation_authorized)

    def _note_primary_success(self,facts):
        self.consecutive_faults=0
        if not self.unhealed_faults or self.fault_context!=self._fault_scope(facts):return
        health=self._call(self.health_probe,self.primary,facts) if self.health_probe else None
        if not self._healthy(facts,health):
            self.recovery_good_since=None;self.recovery_good_frames=0
            return  # A valid proposal alone never clears recurring fault history.
        if self.recovery_good_since is None:self.recovery_good_since=facts.now
        self.recovery_good_frames+=1
        if (self.recovery_good_frames>=self.policy.healthy_shadow_frames
                and facts.now-self.recovery_good_since>=max(self.policy.failback_cooldown_s,self.policy.healthy_shadow_span_s)):
            self.unhealed_faults=0
            self.recovery_good_since=None;self.recovery_good_frames=0
            self.recovery_probation_authorized=False

    def _fault(self, facts, exc):
        self.total_algorithm_faults += 1
        self.consecutive_faults += 1
        self.last_fault = str(exc)
        self.last_fault_sequence = facts.sequence
        scope=self._fault_scope(facts)
        if self.fault_context!=scope:self.unhealed_faults=0
        self.fault_context=scope;self.unhealed_faults+=1
        self.recovery_good_since=None;self.recovery_good_frames=0
        self.recovery_probation_authorized=False
        self._retire(self.primary)
        self.quarantined, self.primary = self.primary, None
        self.shadow_frames = 0
        self.shadow_since = None
        self.failback_ready = False

    def _recover(self, facts):
        if self.primary is not None or self.recoverer is None or facts.now-self.last_recovery_at < self.policy.recovery_interval_s:
            return
        self.last_recovery_at = facts.now
        candidate = self._call(self.recoverer, facts, self.last_fault)
        if candidate is None:
            return
        if self._is_quarantined(candidate):
            raise AlgorithmFault("Recovery returned the quarantined partially evaluated object")
        try:
            self._check_port(candidate)
        except IntegrationError as exc:
            raise AlgorithmFault(str(exc)) from exc
        self.primary = candidate

    def _wait(self, facts, status):
        # Host services any latched OFF/deadline independently; this never reenables.
        return self._pack(facts,'safety_wait',Decision(status=status))

    def _shadow(self, facts):
        self._recover(facts)
        if self.primary is None or not callable(getattr(self.primary, 'observe', None)):
            return False
        health = self._call(self.primary.observe, facts)
        ready = self._healthy(facts,health)
        if not ready:
            self.shadow_frames = 0; self.shadow_since = None
            return False
        context = self._context(facts)
        if self.shadow_context != context:
            self.shadow_frames = 0; self.shadow_since = None; self.shadow_context = context
        self._last_shadow_health=health
        self.shadow_frames += 1
        if self.shadow_since is None:
            self.shadow_since = facts.now
        return (self.shadow_frames >= self.policy.healthy_shadow_frames
                and facts.now-self.shadow_since >= self.policy.healthy_shadow_span_s
                and facts.now-self.backup_since >= self.policy.minimum_backup_s
                and facts.now-self.last_failback_at >= self.policy.failback_cooldown_s
                and facts.active_direction == 0 and facts.handoff_safe)

    def evaluate(self, facts):
        if not isinstance(facts, Facts):
            raise PhysicalFactsError("Host Facts snapshot required")
        facts.check()  # Outside algorithm boundary: invalid PV/IO/outputs never degrades.
        if self.session_id is None:
            self.session_id = facts.session_id
        elif self.session_id != facts.session_id:
            raise PhysicalFactsError("A new session requires explicit safe host installation")
        if facts.stop_requested:
            self.pending = self._wait(facts, 'operator_stop')
            return self.pending
        if self.pending is not None and self.pending.facts_key == facts.key and self.pending.context_binding==self._binding(facts):
            return self.pending  # No duplicate evaluation/recovery/permission on same facts.
        if self.last_committed_key is not None and facts.sequence <= self.last_committed_key[1]:
            raise PhysicalFactsError("Host sequence did not advance")
        if self.mode == 'backup':
            try:
                health=self._current_failback_health(facts)
                if health is not None:
                    proposal=self._propose(self.primary,facts)
                    self.pending=self._pack(facts,'primary',proposal.decision,proposal,self.primary,health)
                    return self.pending  # Switch is committed only after a fresh final guard.
                self.failback_ready=None
                if self._shadow(facts):
                    self.failback_ready=FailbackReadiness(self._context(facts),self._last_shadow_health)
            except AlgorithmFault as exc:
                self._fault(facts, exc)  # Backup continues; physical exceptions propagate.
        if self.mode == 'primary':
            if self._recurrence_due(facts):
                if not facts.backup_qualified or facts.active_direction or not facts.handoff_safe:
                    self.pending=self._wait(facts,'primary_recurring_fault_wait')
                    return self.pending
                return self._evaluate_backup(facts)
            fault_this_frame = False
            try:
                self._recover(facts)
                if self.primary is not None:
                    proposal = self._propose(self.primary, facts)
                    self._note_primary_success(facts)
                    self.pending = self._pack(facts,'primary',proposal.decision,proposal,self.primary)
                    return self.pending
            except AlgorithmFault as exc:
                fault_this_frame = True
                self._fault(facts, exc)
                # One explicit clean recovery is attempted before any degradation.
                try:
                    if not self._recurrence_due(facts):self._recover(facts)
                    if self.primary is not None and not self._recurrence_due(facts):
                        proposal = self._propose(self.primary, facts)
                        self._note_primary_success(facts)
                        self.pending = self._pack(facts,'primary',proposal.decision,proposal,self.primary)
                        return self.pending
                except AlgorithmFault as retry:
                    self._fault(facts, retry)
            if self.primary is None and not fault_this_frame:
                self.consecutive_faults += 1  # Persistent unrecovered typed fault, not a new exception.
            if (self._failure_burden(facts) < self.policy.failures_before_backup
                    or not facts.backup_qualified or facts.active_direction or not facts.handoff_safe):
                self.pending = self._wait(facts, 'primary_recovery_wait')
                return self.pending
        return self._evaluate_backup(facts)

    def _evaluate_backup(self,facts,*,controlled_trial=False):
        # Only the native owner may request a bounded root-approved physical
        # trial. This does NOT mark automatic backup performance qualified.
        if not (facts.backup_qualified or controlled_trial) or self.backup_faulted:
            self.pending = self._wait(facts, 'backup_scope_unavailable')
            return self.pending
        try:
            proposal = self._propose(self.backup, facts)
        except AlgorithmFault as exc:
            self._retire(self.backup)
            self.backup_faulted = True
            self.last_fault = str(exc)
            self.total_algorithm_faults += 1
            self.pending = self._wait(facts, 'backup_algorithm_unavailable')
            return self.pending
        self.pending = self._pack(facts,'backup',proposal.decision,proposal,self.backup)
        return self.pending

    def commit(self, evaluation, facts, *, actuated=True):
        """Host commits once BEFORE I/O, after its final fresh Stop/target guard.

        Host reservation/physical ledgers are never rolled back if this fails.
        The host must not emit an ENABLE after any failed commit.
        """
        facts.check()
        if (evaluation is not self.pending or evaluation.facts_key != facts.key
                or evaluation.context_binding!=self._binding(facts)
                or facts.stop_requested or self.last_committed_key == facts.key):
            raise PhysicalFactsError("Superseded/stopped/already committed proposal")
        if evaluation.failback_proof is not None:
            # Recheck CURRENT health/context at commit, not a latched prior frame.
            try:
                health=self._current_failback_health(facts)
            except AlgorithmFault as exc:
                self.pending=None
                self._fault(facts,exc)
                raise
            if health is None:
                self.pending=None;self.failback_ready=None
                return False
        if evaluation.owner is not None:
            try:self._call(evaluation.owner.commit,evaluation.proposal,actuated=actuated)
            except AlgorithmFault as exc:
                self.pending=None
                if evaluation.owner is self.primary:self._fault(facts,exc)
                else:
                    self._retire(evaluation.owner);self.backup_faulted=True
                raise
        if evaluation.engine=='backup' and self.mode!='backup':
            self.mode='backup';self.backup_since=facts.now;self.backup_entries+=1
        elif evaluation.engine=='primary' and self.mode=='backup':
            self.mode='primary';self.failbacks+=1;self.last_failback_at=facts.now
            self.consecutive_faults=0;self.failback_ready=None
            # Fresh actual-qualified failback permits a probationary primary
            # run, but does NOT erase the recurring fault burden. Another real
            # fault returns to backup until sustained healthy evidence clears it.
            self.recovery_probation_authorized=True
            self.recovery_good_since=None;self.recovery_good_frames=0
        self.last_committed_key = facts.key
        self.pending = None
        return True
