"""Explicit unknown-history bootstrap, conditional on existing16/90/90 family.

The bound is NOT measured prior water, an equilibrium estimate, a hardware ID,
or an actual-energy debit. It never initializes unknown history to zero.
"""
from collections import deque
import math
from native_ledger import NativeSafetyError


class NativeStartupHistory:
    GAIN_UPPER=16.;DELAY_S=90.;TAU_S=90.;NEAR_SETTLED_RH=.1
    THERMAL_POLICY='both_temperature_channels_target_band_1p5C_60s_v1'
    THERMAL_BAND_C=1.5;THERMAL_SPAN_S=60.;THERMAL_MAX_GAP_S=3.
    def __init__(self,app):
        self.app=app;self.run_key=None;self.anchor=None;self.upper=None;self.kind='uninitialized'
        self.retired=False;self.retired_at=None;self.rows=deque(maxlen=121);self.last_sequence=None
        self.profile_scope=None
        self.thermal_scope=None;self.thermal_since=None;self.thermal_at=None;self.thermal_sequence=None
        self.thermal_reason='temperature_history'

    def begin_run(self,run_id,now):
        app=self.app;l=app._native_ledger
        key=(l.session_id,run_id)
        if key==self.run_key:return
        if l.frame is None or l.outputs_uncertain or any(not row[-1] for row in l.frame.channels):
            raise NativeSafetyError('Native bootstrap requires fresh confirmed four-OFF')
        if not 0.<=now-l.frame.observed_at<=3.:raise NativeSafetyError('Stale startup OFF proof')
        if not l.initialized:
            # For u(s)<=1 before confirmed OFF, the maximum future positive
            # increment in the approved delayed first-order arrival family is
            # g*(delay+tau). This is a declared engineering assumption only.
            l.adopt_native_history_bound(self.GAIN_UPPER*(self.DELAY_S+self.TAU_S),now)
            kind='UNKNOWN_HISTORY_FAMILY_16_90_90'
        else:kind='RETAINED_NATIVE_ACTUAL_PENDING_SNAPSHOT'
        upper=l.pending_positive_upper(now)
        # On a same-handle warm Start the real clean primary may still own
        # every old input. Do not charge that same water a second time as a
        # startup snapshot. Missing/foreign input retains native price.
        owners=tuple(getattr(app,'_native_engines',{}).values())
        owner=next((o for o in owners if o.pair.name=='humidity'
            and o.installed_session_id==l.session_id),None)
        if owner is not None:
            from native_input_partition import NativeInputPartition
            owner.facade.drain_actual_callbacks(owner.facts())
            upper=NativeInputPartition(l).snapshot(now,owner.facade)['external_pending_upper']
            kind='RETAINED_NATIVE_OWN_PRICE_COMPLEMENT'
        if not math.isfinite(upper):raise NativeSafetyError('Unresolved prior output prevents safe bootstrap')
        self.run_key=key;self.anchor=now;self.upper=upper;self.kind=kind
        self._reset_thermal('temperature_history')
        self.retired=bool(kind=='RETAINED_NATIVE_OWN_PRICE_COMPLEMENT' and upper==0.)
        self.retired_at=now if self.retired else None
        # Keep actual rows across an ordinary same-handle Stop/Start. Context
        # checks below still require current real measurements/temperature.

    def remaining(self,now):
        if self.upper is None:return float('inf')
        return self.upper*math.exp(-max(0.,now-self.anchor-self.DELAY_S)/self.TAU_S)

    def _reset_thermal(self,reason,scope=None):
        self.thermal_scope=scope;self.thermal_since=None;self.thermal_at=None;self.thermal_sequence=None
        self.thermal_reason=reason

    def _observe_thermal(self,now,frame,valid,profile):
        """Eligibility for ordinary indicated feedback, never a response proof."""
        pairs=getattr(self.app.supervisor,'pairs',())
        target=pairs[0].target if pairs else None
        if isinstance(target,bool) or not isinstance(target,(int,float)) or not math.isfinite(target):
            self._reset_thermal('temperature_target_unavailable');return
        if not valid:
            self._reset_thermal('startup_context_invalid');return
        scope=(frame.session_id,(self.app.run or {}).get('id'),frame.target_revision,
            self.app._native_ledger.stop_revision,
            (id(profile),tuple(profile['retained_setpoints']),tuple(self.app.supervisor.operating_setpoints)),target)
        if scope!=self.thermal_scope:self._reset_thermal('temperature_history',scope)
        if any(row[1] is None for row in frame.channels):
            self._reset_thermal('temperature_data_invalid',scope);return
        temperatures=tuple(row[1] for row in frame.channels[:2])
        if any(not math.isfinite(v) or abs(v-target)>self.THERMAL_BAND_C for v in temperatures):
            self._reset_thermal('temperature_outside_target_band',scope);return
        if frame.sequence==self.thermal_sequence:return
        stamp=frame.observed_at
        if self.thermal_at is None or not 0.<stamp-self.thermal_at<=self.THERMAL_MAX_GAP_S:
            self.thermal_since=stamp
        self.thermal_at=stamp;self.thermal_sequence=frame.sequence
        self.thermal_reason=('temperature_band_60s' if stamp-self.thermal_since>=self.THERMAL_SPAN_S
            else 'temperature_band_observing')

    def thermal_eligibility(self,now):
        """Fresh scoped data only; does not retire or reduce inherited water."""
        fresh=self.thermal_at is not None and 0.<=now-self.thermal_at<=self.THERMAL_MAX_GAP_S
        span=max(0.,self.thermal_at-self.thermal_since) if fresh and self.thermal_since is not None else 0.
        ready=bool(fresh and span>=self.THERMAL_SPAN_S)
        reason=self.thermal_reason if fresh or self.thermal_at is None else 'temperature_observation_stale'
        return dict(thermal_startup_ready=ready,thermal_startup_policy=self.THERMAL_POLICY,
            thermal_startup_scope=self.thermal_scope,thermal_startup_reason=reason,
            thermal_startup_span_s=span,
            thermal_startup_remaining_s=max(0.,self.THERMAL_SPAN_S-span) if fresh else 0.)

    def observe(self,now,*,channels=None):
        app=self.app;l=app._native_ledger;f=l.frame
        if f is None or self.run_key is None or f.session_id!=self.run_key[0]:
            self._reset_thermal('startup_context_invalid');return
        profile=(app.run or {}).get('hardware_profile')
        expected_sp=profile.get('retained_setpoints') if isinstance(profile,dict) else None
        scope=(l.session_id,id(profile),tuple(app.supervisor.operating_setpoints))
        valid=bool(app.control_owned and app.supervisor.armed and not app.supervisor.fault
            and not app.emergency.is_set() and not app.pending_stops and not app._stopping
            and not l.outputs_uncertain and 0.<=now-f.observed_at<=3.
            and isinstance(profile,dict) and isinstance(expected_sp,(tuple,list)) and len(expected_sp)==4
            and f.target_revision==(app.run or {}).get('target_revision',0)
            and tuple(row[2] for row in f.channels)==tuple(expected_sp))
        self._observe_thermal(now,f,valid,profile)
        if not valid or self.profile_scope not in (None,scope):
            self.retired=False;self.retired_at=None;self.rows.clear()
            self.profile_scope=scope
            if not valid:return
        self.profile_scope=scope
        if any(row[1] is None for row in f.channels):return
        if f.sequence!=self.last_sequence:
            self.last_sequence=f.sequence
            if all(row[1] is not None for row in f.channels):
                self.rows.append((f.observed_at,(f.channels[2][1]+f.channels[3][1])/2.,
                    (f.channels[0][1]+f.channels[1][1])/2.,f.channels[3][-1]))
        if self.retired or self.remaining(now)>self.NEAR_SETTLED_RH:return
        rows=[r for r in self.rows if 0.<=now-r[0]<=35.]
        settled=bool(len(rows)>=8 and rows[-1][0]-rows[0][0]>=30.
            and all(0.<b[0]-a[0]<=3. for a,b in zip(rows,rows[1:]))
            and all(r[3] for r in rows) and max(r[2] for r in rows)-min(r[2] for r in rows)<=1.
            and rows[-1][1]<=rows[0][1]+.25
            and app.supervisor._temperature_gate.get('allowed') is True)
        if not settled:return
        # Ordinary generic bootstrap transfers no prior/certificate privilege.
        # A continuously warranted thermal output must not force OFF merely
        # to refresh the optional full-profile token. That token remains
        # mandatory at the separate prior/certificate/failback boundaries.
        self.retired=True;self.retired_at=now

    def pre_evaluation_wait(self,facts,*,reserve_s):
        """Positive humidity only; OFF, thermal feedback and Stop are unrelated."""
        if facts.target is None or facts.target<=facts.pv:return False
        pairs=getattr(self.app.supervisor,'pairs',())
        if pairs and pairs[0].target is None:
            return not self.retired  # Legacy RH-only history policy; no invented thermal readiness.
        # This explicit ordinary tracking policy is separate from history
        # retirement. Full inherited pending still reaches primary/generic
        # planning; only the existing bounded indicated role may ignore its
        # worst-case endpoint price without claiming that history is zero.
        return not self.thermal_eligibility(facts.now)['thermal_startup_ready']

    def wait_diagnostics(self,now):
        """Read-only display of the existing coast; never an output deadline."""
        remaining=self.remaining(now)
        thermal=self.thermal_eligibility(now);ready=thermal['thermal_startup_ready']
        stage='ready' if ready else 'thermal_observation';reason=thermal['thermal_startup_reason']
        seconds=thermal['thermal_startup_remaining_s']
        warning=('Temperature is ready for humidity control.' if ready else
            f'Both temperature probes are within target ±1.5 °C. Observing for {math.ceil(seconds)}s more before humidity control.'
            if seconds>0. else
            'Waiting for fresh temperature readings, with both probes within target ±1.5 °C for 60s before humidity control.')
        decay_seconds=(max(0.,self.anchor+self.DELAY_S+self.TAU_S*math.log(
            self.upper/self.NEAR_SETTLED_RH)-now) if math.isfinite(remaining) and remaining>self.NEAR_SETTLED_RH else 0.)
        pairs=getattr(self.app.supervisor,'pairs',())
        if pairs and pairs[0].target is None:
            stage=('ready' if self.retired else 'decay' if decay_seconds>0. else 'observation')
            reason=('history_retired' if self.retired else 'prior_history_decay' if decay_seconds>0.
                else 'history_settle_observation')
            seconds=0. if self.retired else decay_seconds
            warning=('Humidity control is ready.' if self.retired else
                f'Waiting {math.ceil(seconds)}s for the previous humidity response, then checking stable readings.'
                if decay_seconds>0. else
                'Observing the previous humidity response; waiting for stable readings.')
        return dict(native_startup_stage=stage,native_startup_wait_reason=reason,
            native_startup_remaining_s=seconds,native_startup_remaining_upper=remaining,
            native_history_decay_remaining_s=decay_seconds,native_startup_warning=warning,**thermal)

    def metadata(self,now):
        return dict(kind=self.kind,anchor=self.anchor,initial_upper=self.upper,
            remaining_upper=self.remaining(now),retired=self.retired,retired_at=self.retired_at,
            family='conditional engineering16/90/90; not measured water or unique identity',
            default_seconds_to_point1=90.+90.*math.log(2880./.1),**self.thermal_eligibility(now))
