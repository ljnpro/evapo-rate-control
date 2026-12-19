"""Offline CH4 deadline sketch. No threads, ports, filesystem or ENABLE writes.

The owner calls service() on its existing serialized writer. Readbacks must be
fresh, complete frames validated by the real protocol adapter. This coordinator
does not establish physical relay/atomizer timing or replace the pair interlock.
"""
from dataclasses import dataclass
import math
from threading import Lock, RLock
from functools import wraps


def state_locked(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        with self._state_lock:return method(self, *args, **kwargs)
    return call


class OffUnconfirmed(RuntimeError):
    pass


@dataclass(frozen=True)
class Readback:
    at: float
    disabled: bool
    output: float


class MistDeadline:
    def __init__(self, *, observe_s=.1, startup_timeout_s=5.):
        if not .05 <= observe_s <= .5 or not 1. <= startup_timeout_s <= 15.:
            raise ValueError("Bounded prototype observation/startup intervals required")
        self.observe_s = observe_s
        self.startup_timeout_s = startup_timeout_s
        self.generation = 0
        self.dose = None
        self.off_required = False
        self.fault = None
        self.events = []
        self.observations = []
        self.observed_segments = []
        self._last_observation = None
        self._service_lock = Lock()
        self._state_lock = RLock()

    @state_locked
    def _event(self, event, at, **detail):
        self.events.append(dict(event=event, at=at, generation=self.generation,
            dose_token=self.dose["token"] if self.dose else None,
            execution_mode=self.dose.get("mode","SHORT") if self.dose else None, **detail))

    @state_locked
    def enable_attempt(self, at, duration_s, *, mode="SHORT"):
        """Register BEFORE the owner's already-authorized ENABLE transaction.

        The owner retains existing target, mutual exclusion and OFF-floor guards.
        This registration never sends or schedules an ENABLE command.
        """
        valid_duration=(.05 <= duration_s <= 1. if mode=="SHORT" else
                        1. <= duration_s <= 10. if mode=="TIMED_LONG" else False)
        if not math.isfinite(at) or not math.isfinite(duration_s) or not valid_duration:
            raise ValueError("Explicit bounded dose must match SHORT or TIMED_LONG capability")
        if self.dose is not None or self.off_required or self.fault:
            raise RuntimeError("An outstanding dose/stop must be resolved first")
        if self._last_observation is not None:
            # The short-dose observer was inactive between admissions. Ordinary
            # mist/new runs may have occurred: never bridge that gap as zero MV.
            self._event("observation_gap", at, previous_observation_at=self._last_observation.at,
                        coverage="unknown_while_short_observer_inactive")
            self._last_observation = None
        self.generation += 1
        self.dose = dict(token=self.generation, requested_at=at, duration_s=duration_s, mode=mode,
                         observe_at=at, startup_end=at+self.startup_timeout_s,
                         first_power=None, deadline=None, last_nonpositive_at=at)
        self._event("enable_attempt_registered", at, duration_s=duration_s)
        return self.generation

    @state_locked
    def invalidate(self, at, reason):
        """Stop/Apply/new-run latch: no I/O and no stale callback can re-arm ON."""
        self.generation += 1
        self.off_required = True
        self._event("off_intent", at, reason=reason)

    @state_locked
    def observe(self, token, readback):
        if (not isinstance(readback, Readback) or type(readback.disabled) is not bool
                or not math.isfinite(readback.at) or not math.isfinite(readback.output)
                or not 0. <= readback.output <= 100.):
            raise ValueError("Fresh validated readback required")
        if self._last_observation is not None and readback.at < self._last_observation.at:
            raise ValueError("Readback time moved backwards")
        if self._last_observation is not None:
            last = self._last_observation
            fraction = 0. if last.disabled else last.output/100.
            # Same observed zero-order ledger convention as the host. It is
            # separate from simulator truth; unsampled physical edges are unknown.
            self.observed_segments.append((last.at, readback.at, fraction))
        self.observations.append(readback)
        self._last_observation = readback
        self._event("output_observation", readback.at, token=token,
                    disabled=readback.disabled, output=readback.output)
        dose = self.dose
        if dose is None or token != dose["token"] or token != self.generation or self.off_required or self.fault:
            return  # Preserve physical evidence, discard obsolete scheduling authority.
        if readback.disabled:
            self._event("off_confirmed_without_replay", readback.at)
            self.dose = None
            return
        dose["observe_at"] = readback.at+self.observe_s
        if readback.output <= 0.:dose["last_nonpositive_at"] = readback.at
        if dose["first_power"] is None and readback.at >= dose["startup_end"]:
            self.off_required = True
            return
        if readback.output > 0. and dose["first_power"] is None:
            dose["first_power"] = readback.at
            dose["deadline"] = readback.at+dose["duration_s"]
            self._event("dose_deadline_armed", readback.at, deadline=dose["deadline"],
                readback_transition_window_start=dose["last_nonpositive_at"],
                power_first_observed_at=readback.at)
        elif readback.output <= 0. and dose["first_power"] is not None:
            self.off_required = True  # Do not leave Auto able to resume an old dose.

    @state_locked
    def drain_records(self):
        """Owner persists after critical OFF I/O; preserve the ledger boundary.

        Production must bound its durable queue and inhibit new starts on writer
        failure/backpressure. This isolated sketch does not perform disk I/O.
        """
        records = dict(events=self.events, observations=self.observations,
                       observed_segments=self.observed_segments)
        self.events, self.observations, self.observed_segments = [], [], []
        return records

    @state_locked
    def next_wake(self, at, regular_sample_at):
        if self.fault:
            return None  # Owner must take its existing latched all-channel fault path.
        if self.off_required:
            return at
        if self.dose is None:
            return regular_sample_at
        dose = self.dose
        due = (dose["deadline"] if dose["deadline"] is not None else
               min(dose["observe_at"], dose["startup_end"]))
        return max(at, min(regular_sample_at, due))

    @state_locked
    def admit_nonurgent_io(self, at, worst_case_s):
        """Admission aid, never a hard execution-time guarantee."""
        if self.fault or self.off_required:
            return False
        if self.dose is None:
            return True
        if self.dose["deadline"] is None:
            return False  # Only essential early output observation is allowed.
        return at+worst_case_s < self.dose["deadline"]

    def service(self, writer):
        """One turn on the owner's serialized writer; OFF always precedes a read.

        writer exposes clock(), read_ch4() and disable_ch4(). Its normal disable
        transaction already owns bounded echo reconciliation and full FE proof.
        No event/disk/UI work belongs inside that timing-critical adapter.
        """
        if not self._service_lock.acquire(blocking=False):
            raise RuntimeError("Concurrent writer service is forbidden")
        try:
            if self.fault:
                raise OffUnconfirmed(self.fault)
            at = writer.clock()
            dose = self.dose
            due = (dose is not None and
                   at >= (dose["deadline"] if dose["deadline"] is not None else dose["startup_end"]))
            if self.off_required or due:
                revision = self.generation
                deadline = dose["deadline"] if dose else None
                self._event("off_dispatched", at, deadline=deadline,
                            dispatch_lateness_s=max(0., at-deadline) if deadline is not None else None)
                try:
                    snapshot = writer.disable_ch4()
                    self.observe(dose["token"] if dose else revision, snapshot)
                    if not snapshot.disabled:
                        raise OffUnconfirmed("Fresh readback still reports CH4 enabled")
                except Exception as exc:
                    self.off_required = True
                    self.fault = f"OFF unconfirmed: {exc}"
                    self._event("off_unconfirmed", writer.clock(), error=self.fault)
                    raise OffUnconfirmed(self.fault) from exc
                self._event("off_confirmed", snapshot.at,
                            transaction_s=snapshot.at-at,
                            confirmation_after_deadline_s=(max(0., snapshot.at-deadline) if deadline is not None else None))
                with self._state_lock:
                    self.dose = None
                    if revision == self.generation:self.off_required = False
                return "off"
            if dose is not None and dose["deadline"] is None and at >= dose["observe_at"]:
                revision = dose["token"]
                try:
                    snapshot = writer.read_ch4()
                    self.observe(revision, snapshot)
                except Exception as exc:
                    # Unknown power does not permit another ENABLE or an
                    # unbounded observation loop: hand OFF to the writer next.
                    self.off_required = True
                    self._event("observation_failed", writer.clock(), error=str(exc))
                    return "off_pending"
                return "observe"
            return "idle"
        finally:
            self._service_lock.release()
