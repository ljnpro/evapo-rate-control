"""Pure, bounded feedback control; no device or filesystem I/O.

Operating SP/HY selection belongs to the session transaction, not this module.
The temperature priors come from local 40/70 C heating records. Humidity and
cooling priors remain provisional until controlled actuator data are available.
"""
from __future__ import annotations

from dataclasses import dataclass
import math


ALGORITHM_VERSION = "predictive-duty-v3-mist-r51-far-ramp"
CONTROL_STATE_SCHEMA = 1
MINIMUM_OFF_S = 5.  # Hard ordinary OFF floor, independent of adaptive ON dose.
# Hold maintenance preference, measured from the existing confirmed OFF instant.
# A source hot update may change this without rebasing physical dwell/history.
HEATING_STEADY_OFF_S = 10.
NATIVE_THERMAL_STARTUP_POLICY = 'both_temperature_channels_target_band_1p5C_60s_v1'
# Configurable operating policy, not a pump manufacturer's continuous-duty rating.
DRY_PUMP_MAX_CONTINUOUS_S = 20. * 60.
DRY_PUMP_REST_S = 30.
DRY_ACQUISITION_CONFIRM_S = 15.  # One recorded10s output cycle plus poll/I/O margin.
MIST_UNKNOWN_ON_BUDGET_S = 8.  # Original8 nominal1s corrections, charged as real reported power.
# Far-target DEVELOPMENT lane: net RH evidence moves spacing only. None of these
# prices water, grants authority or validates a response.
MIST_FAR_SPACING_S = (270.,135.,90.,60.)  # By rung; 60s keeps the 45s observer fit window open.
MIST_FAR_MIN_DEFICIT_RH = 8.  # Closer goals stay with the RAW cohort, where reduced pricing matters.
MIST_FAR_ARM_WINDOW_S = 810.  # About three 270s RAW cycles before any deliberate preemption.
MIST_FAR_EVAL_WINDOW_S = 270.
MIST_FAR_NET_LOW_RH = 1.  # About one observed sensor staircase step: below this is no net rise.
MIST_FAR_NET_HIGH_RH = 3.
MIST_FAR_STALL_LIMIT = 3  # Top-rung windows without net rise before standing down.
MIST_FAR_COOLDOWN_S = 1500.  # Quarantine plus room for one fresh isolated RAW 2+2.
MIST_FAR_QUARANTINE_S = 270.  # The same isolation one RAW response gives its successor.
# Declared before any check. Two completed requests is the ladder's own arming count;
# 60s is the late block its net-rise window compares, so each request had time to show.
MIST_FAR_AMPLITUDE_REQUESTS = 2
MIST_FAR_AMPLITUDE_RESPONSE_S = 60.
# The quota and history window: once it passes, retained input no longer blocks funding.
MIST_FAR_COAST_S = 900.
# New DRY starts only: a policy limit on avoidable pump cycling, not a wear model.
DRY_START_BAND_RH = 1.  # About one sensor staircase step; passive loss or a later run handles less.
DRY_RESTART_MIN_S = 120.  # From the last known DRY OFF to a new start; pulse credit keeps the duty.
DRY_COAST_HORIZON_S = 300.  # A measured fall reaching the target by then needs no new start.
DRY_URGENT_RH = 5.  # The PI far band: beyond this the restart wait does not apply.
# Exact sample() text for a newer unaccepted alternative fit, not the selected route.
MIST_ALTERNATIVE_UNCONFIRMED = "Mist prediction unconfirmed; observing ordinary corrections"
# Explicit operator authorization for one legacy episode; not a plant prior.
# Runtime timestamps/costs are retained verbatim, never replaced by these hints.
LEGACY_DRY_CONTEXT_RECOVERY = None

# Observed 40 C / 70 %RH controller response, validated in the preceding
# physical hold. This is a provisional operating reference, not a new 95 % fit.
WARM_MIST_REFERENCE = dict(gain=1.8846309255527933, delay_s=16., tau_s=12.,
                           temperature=40., learned_target=70.,
                           source_run="20261030-134127-2167fa")


@dataclass(frozen=True)
class ControlTuning:
    proportional: float
    integral: float
    prediction_s: float
    slope_tau_s: float
    overshoot_limit: float
    reverse_band: float
    far_band: float
    pulse_credit_s: float = 2.5
    min_dwell_s: float = 5.0


TUNING = {
    "temperature": ControlTuning(.55, .008, 8., 3., .5, .8, 2., pulse_credit_s=1.0),
    # Unidentified actuator dynamics: bounded conservative provisional control.
    "humidity": ControlTuning(.22, .0015, 15., 5., 1., 2., 5.),
}


class ActuatorResponseModel:
    """Identify unknown actuators from a requested bounded correction pulse.

    The observation window includes the delayed tail. No pulse is initiated here;
    an already warranted correction is merely bounded and observed. Fits remain
    provisional and represent local engineering-unit response, not relay proof.
    """

    def __init__(self, kind):
        self.kind = kind
        self.unknown_directions = {-1, 1} if kind == "humidity" else {-1}
        self.fits = {}
        self.pilot = None
        self.history = []
        self.last_observation = None
        self.warning = ""
        self.regime_target = None
        self.command_target = None
        self.generation = 0
        self.models = {}
        self.latest_pv = None
        self.environment_samples = []
        self.reference_attempted = False
        self.motion_samples = []
        self.dry_validation = []
        self.heat_validation = []
        self.mist_validation = []
        self.mist_request_records = []
        self.last_feedback_observation = None
        self.mist_unknown_quantum_s = 1.
        self.last_fit_candidate = None
        self.fit_archive = []
        self.dry_feedback_evidence = None
        self.dry_evidence_checked_at = None
        self.dry_feedback_contrast_at = None
        self.temperature_fit_floor = None

    @staticmethod
    def _fit_untrusted(fit):
        return bool(fit and (fit.get("prediction_rejected") or fit.get("temperature_context_rejected")))

    def _scope_temperature(self, now):
        """A raw-RH gain is local to measured temperature, not just RH target.

        Retiring a fit does not erase delivered physical dose. Old models remain
        available as conservative tail budgets; they are not current forecasts.
        No gain extrapolation or automatic calibration output is performed.
        """
        if self.kind != "humidity" or not self.environment_samples:
            return
        current = self.environment_samples[-1][1]
        changed = False
        for direction,fit in self.fits.items():
            if self._fit_untrusted(fit):
                continue
            reference = fit.get("temperature_reference",fit.get("temperature"))
            if reference is None:
                stamp = fit.get("fitted_at",fit.get("transferred_at"))
                candidates = [(abs(t-stamp),value) for t,value in self.environment_samples
                              if stamp is not None and abs(t-stamp) <= 3.]
                if candidates:
                    reference = min(candidates)[1]
            if reference is not None and math.isfinite(reference):
                fit.setdefault("temperature_reference",float(reference))
                fit.setdefault("temperature_range",[float(reference),float(reference)])
                if abs(current-reference) <= 2.:
                    continue
                reason = "Measured temperature left the fitted context"
            else:
                reason = "Training temperature is unavailable"
            if direction>0 and reference is not None and abs(current-reference)>2.:
                self._open_mist_failure_acquisition(now,fit)
            fit.update(temperature_context_rejected=True,temperature_rejected_at=now,
                       temperature_rejected_value=current,temperature_rejection_reason=reason)
            changed = True
        if changed:
            pilot=self.pilot
            if (getattr(self,"mist_acquisition_epoch",None) is None and pilot is not None
                    and pilot["direction"]>0 and not pilot.get("normal_output_observation")):
                # Statistical window resets cannot refund old unknown input.
                self.mist_acquisition_epoch=dict(opened_at=now,
                    powered_s=pilot.get("reported_power_s",0.),attempts=pilot.get("pulse_count",1),
                    closed=False,failure_fit=None,terminal=bool(pilot.get("unsupported")),legacy_carry=True)
            # New doses belong to a new temperature context. Replacing its fit
            # must never re-attribute earlier doses to the newly learned gain.
            for direction,fit in self.fits.items():
                self.models[(self.generation,direction)] = fit
            self.generation += 1
            self.temperature_fit_floor = now
            if self.pilot is not None:
                self.pilot.update(fit_start=now,generation=self.generation,
                                  reported_power_s=0.,power_samples=0,allowed_history=[],
                                  clean_retries=0,unsupported=False)
            self.warning = "Response context changed; learning current conditions"

    def usable_fit(self, direction):
        if self.environment_samples:
            self._scope_temperature(self.environment_samples[-1][0])
        fit = self.fits.get(direction)
        return fit if fit is not None and not self._fit_untrusted(fit) else None

    def local_rate(self, now, span=60.):
        points = [(t, v) for t, v in self.motion_samples if now-t <= span]
        if len(points) < 12 or points[-1][0]-points[0][0] < span*.6:
            return None
        mt = sum(t for t, v in points)/len(points)
        mv = sum(v for t, v in points)/len(points)
        den = sum((t-mt)**2 for t, v in points)
        return sum((t-mt)*(v-mv) for t, v in points)/den if den else None

    def observe_drying_feedback(self, now):
        """Qualify measured net drying, without claiming a causal gain/model.

        Quiet temperature and declining vapor-pressure proxies at each plausible
        sensor lag reject a merely thermal RH fall. This remains feedback
        evidence, not identification of the pump separately from passive loss.
        """
        if self.kind != "humidity":
            return
        if self.dry_evidence_checked_at is not None and now-self.dry_evidence_checked_at < 5.:
            return
        self.dry_evidence_checked_at = now
        quiet=self.quiet_environment(now)
        compensated=not quiet and self.regulating_environment(now)
        if not quiet and not compensated:
            return
        points = [(t, v) for t, v in self.motion_samples if now-t <= 120.]
        if (len(points) < 30 or points[-1][0]-points[0][0] < 60.
                or any(not 0 < b[0]-a[0] <= 3. for a,b in zip(points,points[1:]))):
            return
        powered = sum(max(0.,min(b,now)-max(a,points[0][0]))*power
                      for a,b,d,power,g in self.history if d == -1)
        if powered < 4.5:
            return
        if any(d == 1 and power > 0 and b > points[0][0]-90.
               for a,b,d,power,g in self.history):
            return  # A falling mist tail is not evidence for a different actuator.
        environment = self.environment_samples
        if len(points) > 61:
            points = [points[round(i*(len(points)-1)/60)] for i in range(61)]
        times, values = zip(*points)
        mt = sum(times)/len(times)
        denominator = sum((t-mt)**2 for t in times)
        span = times[-1]-times[0]
        def decline(series):
            mv = sum(series)/len(series)
            return -span*sum((t-mt)*(v-mv) for t,v in zip(times,series))/denominator
        series = [values]
        drops = [decline(values)]
        for lag in ((0.,10.,20.,30.,45.,60.) if compensated else (0.,10.,20.)):
            corrected, index = [], 0
            for stamp,pv in points:
                query = stamp-lag
                while index+1 < len(environment) and environment[index+1][0] <= query:
                    index += 1
                before, temperature = environment[index]
                if query < before:
                    return
                if query != before:
                    if index+1 >= len(environment):
                        return
                    after, following = environment[index+1]
                    if not 0 < after-before <= 3.:
                        return
                    temperature += (following-temperature)*(query-before)/(after-before)
                if not 0. <= temperature <= 200.:
                    return
                reference = self._log_saturation_pressure(environment[-1][1])
                corrected.append(pv*math.exp(self._log_saturation_pressure(temperature)-reference))
            drops.append(decline(corrected))
            series.append(corrected)
        # At a steady hold, zero NET motion can mean that drying balances an
        # ingress load. Require a present, repeatable powered/OFF contrast for
        # continuing I in that case; an old successful run is not enough.
        contrast = False
        pairs = []
        j = 0
        for i,stamp in enumerate(times):
            while j+1 < i and times[j+1] <= stamp-15.:
                j += 1
            if 12. <= stamp-times[j] <= 20.:
                pairs.append((j,i))
        for lag in (0.,10.,20.,30.,45.,60.):
            if len(pairs) < 15:
                break
            inputs = [sum(max(0.,min(b,times[i]-lag)-max(a,times[j]-lag))*p
                          for a,b,d,p,g in self.history if d == -1)/(times[i]-times[j])
                      for j,i in pairs]
            mean_input = sum(inputs)/len(inputs)
            centered = [value-mean_input for value in inputs]
            variance = sum(value*value for value in centered)/len(centered)
            if variance < .008 or max(inputs)-min(inputs) < .2:
                continue
            supported = True
            for signal in series:
                rates = [(signal[i]-signal[j])/(times[i]-times[j]) for j,i in pairs]
                mean_rate = sum(rates)/len(rates)
                beta = sum(x*(y-mean_rate) for x,y in zip(centered,rates))/(variance*len(rates))
                noise = sum((y-mean_rate-beta*x)**2 for x,y in zip(centered,rates))/len(rates)
                # Overlapping differences are not independent observations.
                effective_samples = max(2.,(span-15.)/20.-2.)
                stderr = math.sqrt(noise/max(1e-9,variance*effective_samples))
                if beta >= -max(.003,2.5*stderr):
                    supported = False
                    break
            if supported:
                contrast = True
                self.dry_feedback_contrast_at = now
                break
        if min(drops) >= .10 or contrast:
            response_times = [times[i] for j,i in pairs
                              if all(signal[j]-signal[i] >= .04 for signal in series)]
            prior_response = ((self.dry_feedback_evidence or {}).get("response_at",times[0]))
            self.dry_feedback_evidence = dict(observed_at=now, pv=points[-1][1],
                temperature=environment[-1][1], powered_s=powered,
                minimum_net_decline=min(drops), span_s=span,
                source="measured_dry_pulse_contrast" if contrast else "measured_net_drying",
                observed_motion_per_power_s=max(0.,min(drops))/powered,
                response_at=max(response_times,default=prior_response),
                compensated_regulation=compensated,
                gain_identified=False)

    def drying_feedback_observed(self, now, pv):
        evidence = self.dry_feedback_evidence
        if not evidence or now < evidence["observed_at"]:
            return False
        if (not self.environment_samples or not 0 <= now-self.environment_samples[-1][0] <= 3.
                or abs(self.environment_samples[-1][1]-evidence["temperature"]) > (2. if evidence.get("compensated_regulation") else 1.5)
                or abs(pv-evidence["pv"]) > 10.):
            return False
        if now-evidence["observed_at"] > 900.:
            # An ongoing, measured correction must not become an unknown pilot
            # merely because a balanced load has zero net RH slope. This renews
            # bounded feedback permission only, never gain/response freshness.
            intervals=[(max(a,now-300.),min(b,now),d,p) for a,b,d,p,g in self.history if b>now-300.]
            coverage=sum(max(0.,b-a) for a,b,d,p in intervals)
            if coverage<90.:
                return False
        return True

    def mist_response_pending(self, now):
        if abs(self.pending_effect(now,1)) > .1:
            return True
        # No fitted mist response does not mean that delivered mist vanished.
        for a,b,d,power,generation in self.history:
            if d != 1 or power <= 0 or now-b >= 180.:
                continue
            model = (self.fits.get(1) if generation == self.generation
                     else self.models.get((generation,1)))
            if model is None or self._fit_untrusted(model):
                return True
        return False

    def validate_drying(self, now, pv, active_direction, output):
        """Check an identified dry model against later, actually powered data.

        Constant ON identifies net motion, not separate gain and passive load.
        Keep a rejected fit and every dose for audit, but stop extrapolating its
        invented gain/tail. This path never initiates a calibration pulse.
        """
        if self.motion_samples and not 0 < now-self.motion_samples[-1][0] <= 10.:
            self.motion_samples = []
        self.motion_samples.append((now, pv))
        self.motion_samples = [(t,v) for t,v in self.motion_samples if now-t <= 180.]
        fit = self.fits.get(-1)
        if (self.kind != "humidity" or fit is None or self._fit_untrusted(fit)
                or active_direction > 0 or not self.environment_samples
                or self.mist_response_pending(now)):
            self.dry_validation = []
            return
        history = self.dry_validation
        temperature = self.environment_samples[-1][1]
        drift=self._dry_drift_reference(fit)
        key = (self.generation, fit.get("fitted_at"), fit["gain"],drift)
        if history and (history[-1][6] != key or not 0 < now-history[-1][0] <= 10.):
            history = []
        expected = dose = 0.
        if history:
            stamp = history[-1][0]
            for start,end,direction,power,generation in self.history:
                if direction == -1 and generation == self.generation and power > 0:
                    length = end-start
                    delta = (self._effect(max(0.,now-start),fit["delay_s"],fit["tau_s"],length)
                             - self._effect(max(0.,stamp-start),fit["delay_s"],fit["tau_s"],length))
                    dose -= fit["gain"]*power*delta
            expected = history[-1][3]+dose+drift*(now-stamp)
            dose += history[-1][4]
        history.append((now,pv,temperature,expected,dose,output,key))
        history = [row for row in history if now-row[0] <= 65.]
        self.dry_validation = history
        if len(history) < 30 or now-history[0][0] < 55.:
            return
        first = history[0]
        # Large thermal transients cannot be used as a drying validation test.
        if not (self.quiet_environment(now) or self.regulating_environment(now)):
            return
        measured, modeled, powered = pv-first[1], expected-first[3], dose-first[4]
        if abs(powered)<.5:
            return  # No meaningful actually delivered dose to challenge.
        residuals=[measured-modeled]
        reference=self._log_saturation_pressure(temperature)
        for lag in (0.,10.,20.,30.,45.,60.):
            corrected=[]
            for stamp,value in ((first[0],first[1]),(now,pv)):
                query=stamp-lag
                before=[point for point in self.environment_samples if point[0]<=query]
                if not before:return
                t,degree=before[-1]
                if t!=query:
                    after=next((point for point in self.environment_samples if point[0]>query),None)
                    if after is None or not 0<after[0]-t<=3.:return
                    degree+=(after[1]-degree)*(query-t)/(after[0]-t)
                corrected.append(value*math.exp(self._log_saturation_pressure(degree)-reference))
            residuals.append(corrected[1]-corrected[0]-modeled)
        residual=min(residuals) if min(residuals)>0 else max(residuals) if max(residuals)<0 else 0.
        fit["validation_residual_rh"] = residual
        fit["validation_span_s"] = now-first[0]
        if abs(residual) > max(.5, .5*abs(powered)):
            fit.update(prediction_rejected=True, rejected_at=now, rejected_pv=pv,
                       rejection_reason="Powered response no longer predicts observed humidity")
            self.warning = "Drying response changed; using measured trend"

    def _dry_drift_reference(self, fit):
        if "identified_drift_per_s" not in fit:
            candidate=self.last_fit_candidate
            same=bool(candidate and candidate.get("fitted_at")==fit.get("fitted_at")
                      and candidate.get("gain")==fit.get("gain"))
            # On R19 migration the retained original fit candidate predates
            # powered residual adaptation. Do not call that residual ingress.
            fit["identified_drift_per_s"]=(candidate["drift_per_s"] if same else fit["drift_per_s"])
        return fit.get("off_observed_drift_per_s",fit["identified_drift_per_s"])

    @staticmethod
    def _mist_kernel_snapshot(fit):
        return dict(gain=fit["gain"],delay_s=fit["delay_s"],tau_s=fit["tau_s"],
                    gain_standard_error=fit.get("gain_standard_error",0.))

    def _mist_input_parts(self,model,a,b,p):
        """One immutable input-time basis for fit, validation and prediction."""
        cursor=a;parts=[]
        for kernel in model.get("fixed_prior_kernel_lineage",[]):
            stop=min(b,kernel["until"])
            if stop>cursor:parts.append((cursor,stop,p,kernel,True));cursor=stop
            if cursor>=b:return parts
        if b>cursor:parts.append((cursor,b,p,model,False))
        return parts

    def _mist_response_curve(self,times,intervals,model,*,sigma=0.):
        groups={}
        for a,b,p in intervals:
            for start,end,fraction,kernel,fixed in self._mist_input_parts(model,a,b,p):
                gain=max(0.,kernel["gain"]+sigma*kernel.get("gain_standard_error",0.))
                key=(gain,kernel["delay_s"],kernel["tau_s"])
                groups.setdefault(key,[]).append((start,end,fraction))
        result=[0.]*len(times)
        for (gain,delay,tau),rows in groups.items():
            result=[old+gain*value for old,value in zip(result,self._dose_curve(times,rows,delay,tau))]
        return result

    def _mist_positive_episodes(self):
        # Generation/power-fraction bookkeeping is not another physical start.
        episodes=[]
        for a,b,d,p,g in self.history:
            if d!=1 or p<=0.:continue
            if episodes and abs(episodes[-1][1]-a)<1e-9:
                episodes[-1]=(episodes[-1][0],b)
            else:episodes.append((a,b))
        return episodes

    def qualified_mist_request_s(self,fit):
        """Waveform authority comes from retained accepted TRAIN proof only."""
        return self._qualified_mist_request_in_generation(fit,self.generation)

    def _qualified_mist_request_in_generation(self,fit,generation):
        """Read an original proof in its OWN generation; grants no authority."""
        if fit is None or fit.get("reference_transfer") or self._fit_untrusted(fit):return None
        proof=fit.get("mist_waveform_proof")
        if (not isinstance(proof,dict) or proof.get("kind")!="actual_train_mature_requests"
                or not isinstance(proof.get("fit_identity"),(tuple,list))
                or tuple(proof["fit_identity"])!=self._mist_fit_identity(fit)
                or proof.get("generation")!=generation
                or proof.get("training_start")!=fit.get("training_start")
                or proof.get("training_end")!=fit.get("training_end")
                or proof.get("temperature_reference")!=fit.get("temperature_reference")):
            return None
        start,end=proof.get("training_start"),proof.get("training_end")
        if (not all(isinstance(v,(int,float)) and not isinstance(v,bool) and math.isfinite(v)
                    for v in (start,end)) or not start<end):return None
        requests=proof.get("requests")
        if not isinstance(requests,list) or not requests:return None
        durations=[]
        for request in requests:
            if not isinstance(request,dict):return None
            duration=request.get("requested_s");actual=request.get("actual_intervals")
            if (not isinstance(duration,(int,float)) or isinstance(duration,bool)
                    or not math.isfinite(duration) or not 0.<duration<=10.
                    or not isinstance(actual,list) or not actual):return None
            if any(not (isinstance(row,(tuple,list)) and len(row)==3
                        and all(isinstance(v,(int,float)) and not isinstance(v,bool) and math.isfinite(v) for v in row)
                        and row[0]<row[1] and 0.<row[2]<=1.) for row in actual):return None
            if (min(row[0] for row in actual)+fit["delay_s"]<proof["training_start"]
                    or max(row[1] for row in actual)+fit["delay_s"]+2.*fit["tau_s"]>proof["training_end"]):
                return None
            durations.append(float(duration))
        minimum=min(durations)
        if proof.get("minimum_request_s")!=minimum:return None
        held=fit.get("mist_heldout_waveform_proof")
        if (held and held.get("kind")=="accepted_novel_heldout_requests"
                and tuple(held.get("fit_identity",()))==self._mist_fit_identity(fit)
                and held.get("generation")==generation and held.get("training_end")==fit.get("training_end")
                and held.get("validated_at")==fit.get("fitted_at")):
            requests=held.get("requests",[])
            if requests and all(r[0]>fit["training_end"] and r[1]+fit["delay_s"]+2.*fit["tau_s"]<=fit["fitted_at"]
                                and r[2]>0 and r[3]>0 and r[4]==generation for r in requests):
                minimum=min(minimum,min(r[2] for r in requests))
        return minimum

    def mist_acquisition_usage(self):
        """Resource episode costs, distinct from statistical/pending MV input."""
        state=getattr(self,"mist_acquisition_epoch",None)
        if state is not None:
            return state["powered_s"],state["attempts"]
        pilot=self.pilot
        return ((pilot.get("reported_power_s",0.),pilot.get("pulse_count",1))
                if pilot is not None and pilot["direction"]>0 else (0.,0))

    def _mist_bridge_interval_upper(self,a,b,generation,default):
        service=getattr(self,'mist_feedback_service',None)
        if isinstance(service,dict):
            for request in service.get('records',[]):
                start=request.get('enabled_at')
                if start is not None and start<=a and b<=request.get('off_at',float('inf')):
                    return max(default,request['upper_gain'])
        bridge=getattr(self,'mist_context_bridge',None)
        if not isinstance(bridge,dict):return default
        for request in bridge.get('requests',[]):
            start=request.get('enabled_at')
            if (start is not None and request['generation']==generation and start<=a
                    and b<=request.get('off_at',float('inf'))):
                return max(default,bridge['upper_gain'])
        return default

    def _service_record_for_interval(self,a,b):
        service=getattr(self,'mist_feedback_service',None)
        if not isinstance(service,dict):return None
        return next((r for r in reversed(service['records']) if r.get('enabled_at') is not None
            and r['enabled_at']<=a and b<=r.get('off_at',float('inf'))),None)

    @staticmethod
    def _service_tail_value(envelope,age):
        rows=envelope['tail'];age=max(0.,age)
        if age>=270.:return envelope['terminal']*math.exp(-(age-270.)/90.)
        # Each left bin stores the largest remaining rise from ANY recorded
        # point in that bin; later bins also remain possible.
        left=max(t for t,v in rows if t<=age)
        return max(v for t,v in rows if t>=left)

    def _service_pool(self,now,*,include_margin=True):
        s=getattr(self,'mist_feedback_service',None)
        if not isinstance(s,dict):return 0.,set()
        rows=[r for r in s['records'] if r.get('envelope_snapshot') and r.get('first_positive_at') is not None]
        if not rows:return 0.,set()
        r=max(rows,key=lambda x:x['first_positive_at']);age=max(0.,now-r['first_positive_at'])
        snapshot=r['envelope_snapshot']
        margin=snapshot['margin']*math.exp(-max(0.,age-270.)/90.)
        value=self._service_tail_value(snapshot,age)+(margin if include_margin else 0.)+r.get('pool_extra',0.)*math.exp(-max(0.,age-90.)/90.)
        return value,set(r.get('pool_ids',[r['reserved_at']]))

    @staticmethod
    def _service_revoke(s,now):
        s['envelope']=None;s['candidate_failed']=True;s['relearn_after']=now
        for record in s['records']:
            record['envelope_snapshot']=None
            if not record.get('closed'):record['observation_ready']=False

    @staticmethod
    def _service_inconclusive(s,r,temperature,pv):
        r.update(closed=True,classification='inconclusive',whole=False)
        s['inconclusive']+=1
        if s['inconclusive']-s['inconclusive_at_witness']>=6:
            if not s['inhibited']:s['inhibited_context']=(temperature,pv)
            s['inhibited']=True

    def _service_paid_timing_extra(self,r,envelope,age=0.):
        coverage=r.get('timing_excess_coverage')
        if (not isinstance(coverage,dict) or envelope.get('timing_policy')!='paid-timing-v1'
                or coverage.get('frozen_at')!=envelope.get('frozen_at')
                or coverage.get('reference_span')!=envelope['actual_span']
                or tuple(coverage.get('context',()))!=tuple(envelope['context'])
                or r['reserved_at']<=envelope['frozen_at']
                or coverage.get('reserved_exposure')!=r['exposure']):return None
        first=r.get('first_positive_at');off=r.get('off_at')
        if first is None or off is None or off-first>coverage['reserved_exposure']+1e-9:return None
        intervals=r.get('actual_intervals')
        if not intervals:return None
        cut=first+envelope['actual_span'];remaining=0.
        for a,b,p in intervals:
            a=max(a,cut)
            if b>a:remaining+=coverage['upper_gain']*p*max(0.,b-a-self._effect(max(0.,first+age-a),90.,90.,b-a))
        return remaining

    def _service_check_snapshot(self,s,r,now,pv):
        snapshot=r.get('envelope_snapshot');first=r.get('first_positive_at')
        if snapshot is None or first is None or r.get('monitor_superseded') or r.get('off_at') is None:return False
        limit=snapshot['peak']+snapshot['margin']+r.get('pool_extra',0.)+r.get('old_upper',0.)
        paid=self._service_paid_timing_extra(r,snapshot)
        if r['off_at']-first>snapshot['actual_span']+1e-9 and paid is None:
            self._service_revoke(s,now);r['timing_out_of_scope']=True;return False
        limit+=paid or 0.
        if pv>r['pv']+limit:
            self._service_revoke(s,now);r['envelope_breached_at']=now;return False
        return True

    def _service_observe(self,now,pv,allowed):
        if self.kind!='humidity':return
        s=getattr(self,'mist_feedback_service',None)
        if s is None:
            s=dict(records=[],buffer=[],permissions=0,actual_s=0.,witnesses=0,failed=0,inconclusive=0,
                failed_at_witness=0,inconclusive_at_witness=0,
                inhibited=False,training=[],validation=[],candidate=None,envelope=None)
            self.mist_feedback_service=s
        if 'ownership_policy_declared_at' not in s:
            s['ownership_policy_declared_at']=now
            s['legacy_ownership_cohorts']=(s.get('legacy_ownership_cohorts',[])+[dict(at=now,
                eligibility='legacyownership-unattested',training=s['training'],validation=s['validation'],
                candidate=s.get('candidate'),envelope=s.get('envelope'))])[-8:]
            self._service_revoke(s,now)  # Old reduced snapshots cannot price unknown ownership.
            s['training']=[];s['validation']=[];s['candidate']=None
            for record in s['records']:
                record['whole']=False;record['ownership_unattested_at']=now
                record['monitor_superseded']=True
        if 'timing_policy_declared_at' not in s:
            s['timing_policy_declared_at']=now
            old=s.get('candidate')
            if old and not s.get('candidate_failed') and not s.get('envelope'):
                s['past_candidates']=(s.get('past_candidates',[])+[old])[-8:]
                s['past_validation']=(s.get('past_validation',[])+[list(s['validation'])])[-8:]
                s['candidate']=dict(old,timing_policy='paid-timing-v1',frozen_at=now,
                    original_training_frozen_at=old['frozen_at'])
                s['validation']=[]  # Only future permissions may test this new declaration.
                first_id=old.get('training_ids',[None])[0] if old.get('training_ids') else None
                first_record=next((r for r in s['records'] if r['reserved_at']==first_id),None)
                if first_record and first_record.get('physical_context') is not None:
                    s['context_anchor']=tuple(first_record['physical_context'])
        temperature=self.environment_samples[-1][1] if self.environment_samples else None
        if temperature is None:return
        row=(now,pv,temperature,bool(allowed))
        # Reduced outstanding bounds are context-dependent too, including
        # snapshots whose observation window has already closed.
        for record in s['records']:
            snap=record.get('envelope_snapshot')
            if snap and (max(0.,snap['temperature_range'][0]-temperature,temperature-snap['temperature_range'][1])>1.
                    or max(0.,snap['pv_range'][0]-pv,pv-snap['pv_range'][1])>10.):
                self._service_revoke(s,now);break
        current=self.fits.get(1)
        if self.mist_prediction_confident(current):
            identity=self._mist_fit_identity(current)
            if s.get('last_primary_identity')!=identity:
                s['last_primary_identity']=identity;s['inhibited']=False
                s['failed_at_witness']=s['failed'];s['inconclusive_at_witness']=s['inconclusive']
            far=s.get('far_lane')
            if far and far.get('rung'):far.update(rung=0,changed_at=now,stalls=0,status='qualified_route')
        if not s['buffer'] or now-s['buffer'][-1][0]>=2.5:
            s['buffer'].append(row);s['buffer']=[r for r in s['buffer'] if now-r[0]<=900.]
        for r in s['records']:
            start=r.get('enabled_at');off=r.get('off_at',now)
            if start is not None:
                positive=[(max(a,start),min(b,off),p) for a,b,d,p,g in self.history if d==1 and p>0. and min(b,off)>max(a,start)]
                actual=sum((b-a)*p for a,b,p in positive)
                r['actual_intervals']=positive
                s['actual_s']+=max(0.,actual-r.get('actual_s',0.));r['actual_s']=max(r.get('actual_s',0.),actual)
                if positive and r.get('first_positive_at') is None:r['first_positive_at']=positive[0][0]
                if positive:r['full_mv']=all(abs(p-1.)<=1e-9 for a,b,p in positive)
                execution=next((x for x in getattr(self,'mist_request_execution_records',[]) if x['enabled_at']==start and x['off_at']==r.get('off_at')),None)
                if execution and execution.get('complete') and execution.get('completion_provenance')=='verified_SHORT_deadline_receipt':r['verified']=True
            if self._service_check_snapshot(s,r,now,pv):
                if now-r['first_positive_at']>=r['envelope_snapshot'].get('ready_s',120.):r['observation_ready']=True
            if r.get('closed'):continue
            if r.get('far_lane') or r.get('far_lane_preempted_at') is not None:
                # DEVELOPMENT or deliberately overlapped water is never a witness,
                # failure, TRAIN or VALID outcome. Actual input above stays accounted.
                if r.get('off_at') is not None or (start is None and now-r['reserved_at']>=15.):
                    r.update(closed=True,whole=False,classification='far_lane_development')
                continue
            if not r['samples'] or now-r['samples'][-1][0]>=2.5:r['samples'].append(row)
            if start is None and now-r['reserved_at']>=15.:
                self._service_inconclusive(s,r,temperature,pv)
                continue
            first=r.get('first_positive_at')
            if first is None:
                if r.get('off_at') is not None:
                    self._service_inconclusive(s,r,temperature,pv)
                continue
            if now<first+270. or r.get('off_at') is None:continue
            r['closed']=True
            baseline=[x for x in r['samples'] if first-60.<=x[0]<first]
            post=[x for x in r['samples'] if first+20.<=x[0]<=first+270.]
            opposing=any(d<0 and p>0. and b>first-240. and a<now for a,b,d,p,g in self.history)
            if opposing:r['whole']=False;r['opposing_input']=True
            if len(baseline)<8 or len(post)<12 or not all(x[3] for x in baseline+post) or opposing:
                self._service_inconclusive(s,r,temperature,pv);continue
            variants=[];noises=[]
            def temperature_at(stamp):
                env=self.environment_samples
                for i,(t,value) in enumerate(env):
                    if t==stamp:return value
                    if t>stamp:
                        if i==0 or t-env[i-1][0]>3.:return None
                        before,prior=env[i-1];return prior+(value-prior)*(stamp-before)/(t-before)
                return None
            for lag in (None,0.,10.,20.,30.,45.,60.):
                series=[]
                for x in baseline+post:
                    temp=temperature_at(x[0]-lag) if lag is not None else x[2]
                    if temp is None:series=[];break
                    value=x[1] if lag is None else x[1]*math.exp(self._log_saturation_pressure(temp)-self._log_saturation_pressure(temperature))
                    series.append((x[0],value))
                if not series:continue
                pre=series[:len(baseline)];later=series[len(baseline):]
                bt=sum(t for t,v in pre)/len(pre);by=sum(v for t,v in pre)/len(pre)
                slope=sum((t-bt)*(v-by) for t,v in pre)/max(1e-9,sum((t-bt)**2 for t,v in pre))
                blocks={}
                for t,v in pre:blocks.setdefault(int((t-first)//10),[]).append(v-by-slope*(t-bt))
                block_values=[sum(v)/len(v) for v in blocks.values()]
                noises.append(math.sqrt(sum(v*v for v in block_values)/max(1,len(block_values))))
                variants.append(max(v-by-slope*(t-bt) for t,v in later))
            noise=max(noises,default=float('inf'))
            # Raw plus conservative thermal alternatives must agree; no gain
            # is inferred from a net rise divided by powered duration.
            thermal_allowance=max(x[1] for x in baseline+post)*abs(math.expm1(
                self._log_saturation_pressure(max(x[2] for x in baseline+post))-
                self._log_saturation_pressure(min(x[2] for x in baseline+post))))
            innovation=max(variants,default=0.);witness=min(variants,default=0.)
            threshold=max(.2,3.*noise)
            maintained=abs(r['target']-pv)<=2.5
            r.update(witness=witness,noise=noise,thermal_allowance=thermal_allowance,maintained=maintained,
                response_variant_count=len(variants))
            if len(variants)==7 and witness>threshold:
                r['classification']='progress';s['witnesses']+=1
                s['failed_at_witness']=s['failed'];s['inconclusive_at_witness']=s['inconclusive']
            elif maintained:r['classification']='maintained'
            elif len(variants)==7 and innovation+threshold<=.2:
                r['classification']='failed';s['failed']+=1
            else:r['classification']='inconclusive';s['inconclusive']+=1
            if s['failed']-s['failed_at_witness']>=2 or s['inconclusive']-s['inconclusive_at_witness']>=6:
                if not s['inhibited']:s['inhibited_context']=(temperature,pv)
                s['inhibited']=True
            if r['classification']=='progress':s['inhibited']=False
            # Entire closure and eligibility were declared before permission.
            # Overlapped/aborted/larger-input episodes cannot prove MIN bounds.
            actual_span=r.get('off_at',first)-first
            if (not r['whole'] or r['dose_s']!=r['quantum'] or not r.get('verified') or not r.get('full_mv')
                    or len(variants)!=7
                    or r['classification'] not in ('progress','maintained') or actual_span<=0.):continue
            values=[x for x in r['samples'] if first<=x[0]<=first+270.]
            if not values:continue
            base=baseline[-1][1]
            terminal=sum(r['upper_gain']*p*max(0.,b-a-self._effect(first+270.-a,90.,90.,b-a))
                for a,b,p in positive)+r['incoming']*math.exp(-2.)
            margin=max(1.,3.*noise)+thermal_allowance
            peak=max(0.,max(x[1]-base for x in values))+terminal
            tail=[]
            for age in (0.,30.,60.,90.,120.,180.,270.):
                edges=(0.,30.,60.,90.,120.,180.,270.)
                end=edges[min(edges.index(age)+1,len(edges)-1)]
                inside=[x for x in values if first+age<=x[0]<=first+end]
                if not inside:inside=[min(values,key=lambda x:abs(x[0]-(first+age)))]
                remaining=max(max(0.,max(y[1] for y in values if y[0]>=x[0])-x[1]) for x in inside)
                tail.append((age,remaining+terminal))
            item=dict(peak=peak,tail=tail,terminal=terminal,margin=margin,
                incoming=r['incoming'],incoming_uncovered=r.get('incoming_uncovered',0.),actual_span=actual_span,temperature_range=[min(x[2] for x in baseline+values),max(x[2] for x in baseline+values)],
                pv_range=[min(x[1] for x in baseline+values),max(x[1] for x in baseline+values)],
                context=r['context'],record_id=r['reserved_at'])
            if item['temperature_range'][1]-item['temperature_range'][0]>1.:continue
            candidate=s['candidate']
            if s.get('candidate_failed'):
                if r['reserved_at']<=s.get('relearn_after',float('inf')):continue
                if s.get('candidate'):s['past_candidates']=(s.get('past_candidates',[])+[s['candidate']])[-8:]
                s['training']=[];s['validation']=[];s['candidate']=None
                s['candidate_failed']=False;candidate=None
            if candidate is None:
                if s['training'] and s['training'][-1]['context']!=item['context']:
                    s['past_training']=(s.get('past_training',[])+[s['training']])[-8:]
                    s['training']=[]  # Different waveforms never share a frozen TRAIN envelope.
                if not s['training'] and r.get('physical_context') is not None:
                    s['context_anchor']=tuple(r['physical_context'])  # FIRST clean TRAIN only, never heldout outcomes.
                s['training'].append(item)
                if len(s['training'])==2:
                    a,b=s['training'];s['candidate']=dict(peak=max(a['peak'],b['peak']),
                        tail=[(t,max(a['tail'][i][1],b['tail'][i][1])) for i,(t,v) in enumerate(a['tail'])],
                        terminal=max(a['terminal'],b['terminal']),margin=max(a['margin'],b['margin']),
                        incoming=max(a['incoming'],b['incoming']),actual_span=max(a['actual_span'],b['actual_span']),
                        temperature_range=[min(a['temperature_range'][0],b['temperature_range'][0]),max(a['temperature_range'][1],b['temperature_range'][1])],
                        pv_range=[min(a['pv_range'][0],b['pv_range'][0]),max(a['pv_range'][1],b['pv_range'][1])],
                        context=r['context'],frozen_at=now,timing_policy='paid-timing-v1',training_ids=[a['record_id'],b['record_id']])
                    s['candidate']['ready_s']=next((t for t,v in s['candidate']['tail'] if t>=30. and v<=2.5),270.)
            elif r['reserved_at']>candidate['frozen_at']:
                extra=max(0.,item['incoming']-candidate['incoming'])
                paid_peak=self._service_paid_timing_extra(r,candidate)
                timing_ok=(paid_peak is not None if candidate.get('timing_policy')=='paid-timing-v1'
                    else actual_span<=candidate['actual_span']+1e-9)
                paid_peak=paid_peak or 0.
                passed=(item['context']==candidate['context'] and timing_ok
                    and max(abs(t-sum(candidate['temperature_range'])/2.) for t in item['temperature_range'])<=1.
                    and max(0.,candidate['pv_range'][0]-item['pv_range'][0],item['pv_range'][1]-candidate['pv_range'][1])<=10.
                    and item['peak']<=candidate['peak']+extra+candidate['margin']+paid_peak
                    and all(v<=candidate['tail'][i][1]+extra+candidate['margin']
                        +(self._service_paid_timing_extra(r,candidate,t) or 0.) for i,(t,v) in enumerate(item['tail'])))
                if passed:
                    s['validation'].append(item['record_id'])
                    if len(s['validation'])>=2:
                        s['envelope']=dict(candidate,validated_at=now,validation_ids=list(s['validation']))
                        linked=set(candidate['training_ids']+s['validation'])
                        r['envelope_snapshot']=dict(s['envelope']);r['pool_ids']=list(linked)
                        r['pool_extra']=(max(0.,extra-item['incoming_uncovered'])
                            if candidate.get('timing_policy')=='paid-timing-v1' else extra)
                        for old in s['records']:
                            if old['reserved_at'] in linked:old['covered_span']=candidate['actual_span']
                else:
                    self._service_revoke(s,now)
        # Retain lifetime counters; only completed old observation rows prune.
        s['records']=[r for r in s['records'] if not r.get('closed') or now-r['reserved_at']<=1800.]

    def _mist_bridge_fit(self,bridge):
        fit=self.models.get((bridge['archive_generation'],1))
        return fit if (isinstance(fit,dict) and not self._fit_untrusted(fit)
            and self._mist_fit_identity(fit)==tuple(bridge['archive_identity'])) else None

    def _mist_bridge_validate(self,now,pilot):
        bridge=getattr(self,'mist_context_bridge',None)
        if (not isinstance(bridge,dict) or bridge.get('refuted') or not bridge.get('requests')
                or bridge['generation']!=self.generation or self._mist_bridge_fit(bridge) is None):return
        # Same real collector, never a restored/private sample or new pilot.
        candidate=self._fit_humidity(pilot,_bridge=bridge)
        if candidate is None:return
        if (candidate['generation']!=self.generation or candidate['target']!=self.command_target
                or tuple(candidate['fit_identity'])!=tuple(bridge['archive_identity'])
                or not 0.<=now-candidate['at']<=3.):return
        previous=bridge.get('validation')
        if previous and candidate['at']<=previous['at']:return
        fit=self._mist_bridge_fit(bridge)
        ids={(r[0],r[1],r[4]) for r in candidate['records']}
        executions=candidate['executions']
        if (not executions or any(not any(e['enabled_at']==a and e['off_at']==b and e['generation']==g
                and e['mode']=='SHORT' and e.get('completion_provenance')=='verified_SHORT_deadline_receipt'
                for e in executions) for a,b,g in ids)):return
        # New evidence is local/conditional only. Do not touch fit/proofgen,
        # currentcf, NET, verification closure or any resource counter.
        bridge['validation']=dict(at=candidate['at'],generation=self.generation,
            archive_identity=bridge['archive_identity'],target=self.command_target,
            diagnostics=candidate['diagnostics'],observed_pv_range=candidate['observed_pv_range'],
            observed_temperature_range=candidate['observed_temperature_range'])
        supported=set(tuple(row) for row in bridge.get('supported_ids',[]));supported.update(ids)
        bridge['supported_ids']=list(supported)
        commitments=getattr(self,'mist_commitments',[])
        domain=bridge['domain']
        for request in bridge['requests']:
            key=(request.get('enabled_at'),request.get('off_at'),request['generation'])
            if key not in ids:continue
            request['validated_at']=now
            # Reprice only this actual-linked new request, never prior7.937s.
            if any(r['enabled_at']==key[0] and r['generation']==key[2] for r in commitments):continue
            commitments.append(dict(enabled_at=key[0],off_at=key[1],generation=key[2],
                requested_s=request['dose_s'],qualified_request_s=domain['minimum_request_s'],
                input_limit_s=domain['input_upper_s'],gain_upper=fit['gain']+2.*fit.get('gain_standard_error',0.),
                delay_s=fit['delay_s'],tau_s=fit['tau_s'],fit_identity=bridge['archive_identity'],
                validated_at=now,validated_fit_identity=bridge['archive_identity'],
                basis='actual_linked_current_local_bridge_validation'))
        self.mist_commitments=commitments

    @staticmethod
    def _mist_fit_identity(fit):
        identity=tuple(fit.get(key) for key in ("fitted_at","training_end","training_samples",
            "gain","gain_standard_error","delay_s","tau_s","rmse","validation_rmse"))
        lineage=fit.get("fixed_prior_kernel_lineage",[])
        return identity+(("hybrid_input_basis_v1",)+tuple(value for row in lineage for value in
            (row["until"],row["gain"],row["delay_s"],row["tau_s"],row.get("gain_standard_error",0.)))) if lineage else identity

    def mist_acquisition_closed_without_predictor(self):
        state=getattr(self,"mist_acquisition_epoch",None)
        return bool(state is not None and (state.get("terminal")
                    or state.get("closed") and self.usable_fit(1) is None))

    def _open_mist_failure_acquisition(self,now,fit):
        # Only a genuinely later rejection of a previously qualified predictor
        # opens this episode. Apply/hot/retry calls never call this method.
        if fit.get("validation_kind")!="chronological_heldout" or fit.get("reference_transfer"):return
        state=getattr(self,"mist_acquisition_epoch",None)
        identity=self._mist_fit_identity(fit)
        if state is not None and (not state.get("closed") or state["failure_fit"]==identity
                or state.get("accepted_fit_identity")!=identity):return
        if self.pilot is not None and self.pilot.get("unsupported"):return
        if state is not None:
            self.mist_acquisition_archive=(getattr(self,"mist_acquisition_archive",[])+[dict(state)])[-8:]
        self.mist_acquisition_epoch=dict(opened_at=now,powered_s=0.,attempts=0,
            failure_fit=identity,closed=False)

    def _log_mist_refutation(self,now,fit,reason,intervals):
        """Attribute one refutation before its proof is retired; never affects it."""
        try:
            limit=self.mist_input_authority(fit)
            rows=[tuple(row) for row in intervals or []]
            rejection=getattr(self,'last_mist_kernel_rejection',None)
            matched=rejection if isinstance(rejection,dict) and rejection.get('at')==now else {}
            self.mist_refutation_log=(getattr(self,'mist_refutation_log',[])+[dict(at=now,reason=reason,
                gain=fit.get('gain'),delay_s=fit.get('delay_s'),tau_s=fit.get('tau_s'),input_authority_s=limit,
                challenge_positive_s=sum((b-a)*p for a,b,p in rows),
                out_of_authority_s=sum((b-a)*p for a,b,p in rows if (b-a)*p>limit+1e-9),
                intervals=rows[-8:],coefficient=matched.get('TRAIN_response_coefficient'),
                standard_error=matched.get('TRAIN_standard_error'))])[-16:]
        except Exception:
            pass  # Diagnostic failure never changes the refutation.

    def _refute_mist_kernel(self,now,fit,reason,*,open_resource=True,challenge_intervals=None):
        self._log_mist_refutation(now,fit,reason,challenge_intervals)
        if open_resource:self._open_mist_failure_acquisition(now,fit)
        identity=self._mist_fit_identity(fit);refuted=set()
        for commitment in getattr(self,"mist_commitments",[]):
            if tuple(commitment["fit_identity"])!=identity or commitment.get("validated_at") is not None:continue
            off=commitment.get('off_at',float('inf'))
            challenged=(challenge_intervals is None or any(a<off and b>commitment['enabled_at']
                         for a,b,p in challenge_intervals))
            if not challenged:continue
            # A later challenge cannot turn an old admitted, already matured
            # response into a newly delivered 90/90 dose. Its original pending
            # tail remains in the immutable admission envelope (never zeroed).
            if off+commitment['delay_s']+5.*commitment['tau_s']<=now:
                commitment['matured_admission_preserved_at_refutation']=now
                continue
            commitment["unfulfilled_kernel_refuted_at"]=now;refuted.add(commitment["enabled_at"])
        for onset in getattr(self,"mist_normal_onset_uncertainty",[]):
            if onset["enabled_at"] in refuted:onset["kernel_refuted_at"]=now
        fit.update(prediction_rejected=True,rejected_at=now,rejection_reason=reason)
        self.warning="Mist response no longer predicts new input; preserving history and bounded current correction"

    def mist_prediction_confident(self,fit):
        proof=fit.get("mist_prediction_proof") if fit else None
        return bool(proof and proof.get("available") and proof.get("generation")==self.generation
                    and tuple(proof.get("fit_identity",()))==self._mist_fit_identity(fit)
                    and not self._fit_untrusted(fit))

    def _mist_predictors_compatible(self,old,new):
        if old is new:return True
        # A narrow new fit cannot certify a wider old response by agreeing
        # only at its smallest dose. Compare the whole candidate domain.
        length=max(self.mist_input_authority(old),self.mist_input_authority(new),
            max((r['executed_request_s']+r['timing_bound_s']
                 for r in old.get('mist_execution_proof',{}).get('requests',[])),default=0.))
        if length<=0.:return False
        signal=max(.1,3.*max(old.get("rmse",0.),old.get("validation_rmse",0.),new.get("rmse",0.),new.get("validation_rmse",0.)))
        horizon=length+max(old["delay_s"]+5.*old["tau_s"],new["delay_s"]+5.*new["tau_s"])
        for i in range(41):
            age=horizon*i/40.
            a=self._effect(age,old["delay_s"],old["tau_s"],length)
            b=self._effect(age,new["delay_s"],new["tau_s"],length)
            bound=signal+2.*old.get("gain_standard_error",0.)*a+2.*new.get("gain_standard_error",0.)*b
            if abs(old["gain"]*a-new["gain"]*b)>bound:return False
        return True

    def mist_predictor_for_mode(self,current,mode,context,now):
        if not self.mist_prediction_confident(current):return current
        choices=[current]
        temperature=self.environment_samples[-1][1] if self.environment_samples else None
        for fit in getattr(self,"mist_response_candidates",[]):
            if (self.mist_prediction_confident(fit) and fit.get("mist_execution_proof")
                    and temperature is not None and abs(temperature-fit.get("temperature_reference",temperature))<=fit.get("temperature_scope_c",2.)
                    and self._mist_predictors_compatible(fit,current)):
                choices.append(fit)
        def score(fit):
            domain=self.mist_execution_domain(fit,mode,context)
            return ((domain["input_upper_s"] if domain else 0.),-fit.get("validation_rmse",1.),fit.get("fitted_at",float("-inf")))
        return max(choices,key=score)

    def mist_execution_domain(self,fit,mode,context):
        if not self.mist_prediction_confident(fit):return None
        proof=fit.get("mist_execution_proof")
        if (not isinstance(proof,dict) or proof.get("kind")!="conditional_request_timing_domain"
                or tuple(proof.get("fit_identity",()))!=self._mist_fit_identity(fit)
                or proof.get("generation")!=self.generation):return None
        rows=[r for r in proof.get("requests",[]) if r.get("complete") and r["mode"]==mode
              and tuple(r["context"])==tuple(context)]
        if not rows:return None
        return dict(minimum_request_s=min(r['executed_request_s'] if mode=='NORMAL' else r['planned_s'] for r in rows),
            input_upper_s=max(r["executed_request_s"]+r["timing_bound_s"] for r in rows),
            timing_bound_s=max(r["timing_bound_s"] for r in rows),requests=rows)

    def _remember_mist_commitment(self,enabled_at,requested_s,fit,execution_limit=None,execution_minimum=None,execution_mode=None,execution_context=None):
        if not self.mist_prediction_confident(fit):return
        records=getattr(self,"mist_commitments",[])
        if any(row["enabled_at"]==enabled_at and row["generation"]==self.generation for row in records):return
        domain=(self.mist_execution_domain(fit,execution_mode,execution_context)
                if execution_mode is not None and execution_context is not None else None)
        own_minimum=(execution_minimum if domain and execution_minimum==domain['minimum_request_s']
                     else self.qualified_mist_request_s(fit))
        records.append(dict(enabled_at=enabled_at,generation=self.generation,requested_s=requested_s,
            fit_identity=self._mist_fit_identity(fit),gain_upper=fit["gain"]+2.*fit.get("gain_standard_error",0.),
            delay_s=fit["delay_s"],tau_s=fit["tau_s"],input_limit_s=(self.mist_input_authority(fit) if execution_limit is None else execution_limit),
            qualified_request_s=own_minimum,execution_mode=execution_mode,execution_context=execution_context,
            qualified_request_basis=('own_conditional_execution_domain' if domain else 'original_TRAIN_waveform'),
            basis="supported_kernel_at_admission",
            admitted_input_limit_s=self.mist_input_authority(fit),admitted_gain_upper=fit["gain"]+2.*fit.get("gain_standard_error",0.)))
        self.mist_commitments=[row for row in records if enabled_at-row["enabled_at"]<=900.]

    def _support_mist_request_history(self,fit,requests,now):
        # Validation applies to explicitly challenged real requests, not all
        # old inputs sharing a timestamp/generation or a later fitted model.
        for record in requests:
            execution=next((r for r in getattr(self,"mist_request_execution_records",[]) if
                r["enabled_at"]==record[0] and r["off_at"]==record[1] and r["generation"]==record[4]),None)
            domain=self.mist_execution_domain(fit,execution["mode"],execution["context"]) if execution else None
            self._remember_mist_commitment(record[0],record[2],fit,domain["input_upper_s"] if domain else None,
                domain['minimum_request_s'] if domain else None,execution['mode'] if domain else None,
                execution['context'] if domain else None)
            for row in getattr(self,"mist_commitments",[]):
                if row["enabled_at"]==record[0] and row["generation"]==record[4]:
                    row["validated_at"]=now
                    row["validated_fit_identity"]=self._mist_fit_identity(fit)
                    row["off_at"]=record[1]
                    row["input_limit_s"]=max(row["input_limit_s"],record[3],domain["input_upper_s"] if domain else 0.)
                    row["gain_upper"]=max(row["gain_upper"],fit["gain"]+2.*fit.get("gain_standard_error",0.))
                    row["delay_s"]=max(row["delay_s"],fit["delay_s"])
                    row["tau_s"]=max(row["tau_s"],fit["tau_s"])
                    policy=(execution['executed_request_s'] if execution and execution['mode']=='NORMAL' else record[2])
                    if domain and policy>=domain['minimum_request_s']:
                        row.update(qualified_request_s=min(row['qualified_request_s'],domain['minimum_request_s']),
                            validated_policy_s=policy,
                            execution_mode=execution['mode'],execution_context=tuple(execution['context']),
                            qualified_request_basis='own_linked_conditional_execution_domain')
                        onsets=[o for o in getattr(self,"mist_normal_onset_uncertainty",[]) if o["enabled_at"]==record[0]]
                        row["onset_reserved_s"]=sum(o["seconds_upper"]*o.get("fraction",1.) for o in onsets)
                        remaining=row["input_limit_s"]
                        for onset in onsets:
                            if onset["enabled_at"]==record[0]:
                                take=min(onset["seconds_upper"]*onset.get("fraction",1.),remaining);remaining-=take
                                onset.update(supported_seconds=take,
                                    gain_upper=row["gain_upper"],delay_s=row["delay_s"],tau_s=row["tau_s"],
                                    validated_fit_identity=self._mist_fit_identity(fit),
                                    uncertainty_basis="accepted_conditional_request_timing_domain")
                                onset.pop("kernel_refuted_at",None)

    def mist_training_input_limit(self,fit):
        if self.qualified_mist_request_s(fit) is None:return 0.
        limits=[sum((b-a)*p for a,b,p in r["actual_intervals"]) for r in fit["mist_waveform_proof"]["requests"]]
        held=fit.get("mist_heldout_waveform_proof")
        if held and tuple(held.get("fit_identity",()))==self._mist_fit_identity(fit):
            limits.extend(r[3] for r in held.get("requests",[]))
        return max(limits)

    def mist_input_authority(self,fit):
        if not self.mist_prediction_confident(fit):return 0.
        return max(self.mist_training_input_limit(fit),fit["mist_prediction_proof"].get("max_input_s",0.))

    def _seed_legacy_mist_commitments(self,now,fit):
        if self.kind!="humidity":return
        if not hasattr(self,"mist_legacy_commitments_seeded"):
            legacy=(not hasattr(self,"mist_verification") and not getattr(self,"mist_r32_sample_seen",False)
                    and fit.get("fitted_at",now)<now)
            self.mist_legacy_commitments_seeded=True
            qualified=self.qualified_mist_request_s(fit) if legacy else None
            if qualified is not None and fit.get("validation_kind")=="chronological_heldout":
                rows=getattr(self,"mist_commitments",[])
                for record in getattr(self,"mist_request_records",[]):
                    if (record[4]==self.generation and record[0]>fit["fitted_at"] and record[1]<=now
                            and record[2]>=qualified and record[3]>0):
                        rows.append(dict(enabled_at=record[0],off_at=record[1],generation=record[4],requested_s=record[2],
                            fit_identity=self._mist_fit_identity(fit),gain_upper=fit["gain"]+2.*fit.get("gain_standard_error",0.),
                            delay_s=fit["delay_s"],tau_s=fit["tau_s"],input_limit_s=record[3],qualified_request_s=qualified,
                            basis="retained_authentic_legacy_admission_NOT_new_kernel_proof"))
                self.mist_commitments=rows[-256:]
    def ensure_mist_verification(self,now,fit,pilot=None):
        self._seed_legacy_mist_commitments(now,fit)
        if self.mist_prediction_confident(fit):return
        state=getattr(self,"mist_verification",None)
        if state is not None and not state.get("closed"):return
        if state is not None:
            self.mist_verification_archive=(getattr(self,"mist_verification_archive",[])+[dict(state)])[-8:]
        pilot=self.pilot if pilot is None else pilot
        epoch=getattr(self,"mist_acquisition_epoch",None)
        scoped=bool(epoch is not None and not epoch.get("closed"))
        continued=bool(pilot is not None and pilot["direction"]>0
                       and not pilot.get("normal_output_observation"))
        power=(epoch["powered_s"] if scoped else pilot.get("reported_power_s",0.) if continued else 0.)
        attempts=(epoch["attempts"] if scoped else pilot.get("pulse_count",1) if continued else 0)
        self.mist_verification=dict(opened_at=now,powered_s=power,attempts=attempts,closed=False,
            origin="continued_scoped_acquisition" if scoped else
                   "continued_unknown_acquisition" if continued else "previously_qualified_predictor_verification")

    def mist_verification_remaining(self):
        state=getattr(self,"mist_verification",None)
        if state is None or state.get("closed"):return MIST_UNKNOWN_ON_BUDGET_S,False
        remaining=max(0.,MIST_UNKNOWN_ON_BUDGET_S-state["powered_s"])
        exhausted=state["attempts"]>=math.ceil(MIST_UNKNOWN_ON_BUDGET_S/self.mist_unknown_quantum_s)
        return remaining,exhausted

    @staticmethod
    def mist_uncertain_gain_upper(fit):
        return max(8.,fit["gain"]+2.*fit.get("gain_standard_error",0.)) if fit else 8.

    def _mist_pending_envelopes(self,now,fit=None,*,unvalidated_requests=None,additive_attribution=None,history_tail=()):
        """No negative load or model center can pay for unverified water."""
        external=getattr(self,'external_pending_upper',0.)
        if (isinstance(external,bool) or not isinstance(external,(int,float))
                or not math.isfinite(external) or external<0.):
            raise ValueError('External native pending upper must be finite and nonnegative')
        unknown=external;known=[];used=0.;previous_end=None
        if unvalidated_requests is not None and external>0.:
            unvalidated_requests[('external_native_pending',None)]=external
        service_pool,service_ids=self._service_pool(now);service_pool_used=False
        # Pricing-only native held-input preview: never fitted/stored/counted.
        rows=self.history if not history_tail else self.history+list(history_tail)
        for a,b,d,p,g in rows:
            if d!=1:
                used=0.;previous_end=None;continue
            if previous_end is None or abs(a-previous_end)>1e-9:used=0.
            previous_end=b
            if p<=0.:continue
            service_record=self._service_record_for_interval(a,b)
            if service_record and service_record['reserved_at'] in service_ids:
                first=service_record.get('first_positive_at',a)
                covered_end=first+service_record.get('covered_span',0.)
                stop=min(b,covered_end)
                if stop>a:
                    service_pool_used=True
                    if stop>=b:continue
                    a=stop  # Uncovered actual timing excess still pays full16.
            model=(fit if g==self.generation else self.models.get((g,1)))
            limit=0.  # Actual input needs its own admitted/validated request envelope.
            if limit>0.:
                qualified=self.qualified_mist_request_s(model)
                records=[r for r in getattr(self,"mist_request_records",[]) if r[4]==g and r[0]<=a and b<=r[1]]
                active=getattr(self,"mist_active_request",None)
                requested=(records[-1][2] if records else active[1]
                           if active is not None and active[2]==g and active[0]<=a else None)
                if requested is None or requested<qualified:limit=0.
            snapshots=[row for row in getattr(self,"mist_commitments",[]) if row["generation"]==g
                and row["enabled_at"]<=a and b<=row.get("off_at",float("inf"))]
            snapshot=max(snapshots,key=lambda row:row["enabled_at"]) if snapshots else None
            if (snapshot and not snapshot.get("unfulfilled_kernel_refuted_at")
                    and snapshot.get('validated_policy_s',snapshot["requested_s"])>=snapshot["qualified_request_s"]):
                limit=snapshot["input_limit_s"]
            if snapshot:limit=max(0.,limit-snapshot.get("onset_reserved_s",0.))
            trusted=min((b-a)*p,max(0.,limit-used));split=a+trusted/p
            if trusted>0.:
                length=split-a
                gain=(snapshot["gain_upper"] if snapshot else model["gain"]+2.*model.get("gain_standard_error",0.))
                delay,tau=((snapshot["delay_s"],snapshot["tau_s"]) if snapshot else (model["delay_s"],model["tau_s"]))
                known.append((a,split,p,gain,delay,tau))
            if split<b:
                length=b-split
                upper=self._mist_bridge_interval_upper(a,b,g,self.mist_uncertain_gain_upper(model))
                remaining=upper*p*max(0.,length-self._effect(max(0.,now-split),90.,90.,length))
                unknown+=remaining
                if additive_attribution is not None and remaining>0.:
                    additive_attribution.append(('actual',split,b,p,upper,90.,90.))
                if unvalidated_requests is not None and remaining>0.:
                    matching=[r for r in getattr(self,'mist_request_records',[]) if r[4]==g and r[0]<=a and b<=r[1]]
                    enabled=(snapshot['enabled_at'] if snapshot else matching[-1][0] if matching else a)
                    key=(enabled,g)
                    unvalidated_requests[key]=unvalidated_requests.get(key,0.)+remaining
            used+=(b-a)*p
        if service_pool_used:unknown+=service_pool
        onset_unknown,onset_known=self._mist_onset_envelopes(now,getattr(self,"mist_normal_onset_uncertainty",[]),unvalidated_requests)
        if additive_attribution is not None:
            # Same BD69 optional schema, composed with B4 fractional onset
            # split/route price. Never report known/NET/pool/external credit.
            for row in getattr(self,"mist_normal_onset_uncertainty",[]):
                a,b=row["first_positive_at"]-row["seconds_upper"],row["first_positive_at"]
                p=row.get("fraction",1.)
                trusted=(0. if row.get("kernel_refuted_at") else min((b-a)*p,row.get("supported_seconds",0.)))
                split=a+trusted/p
                upper=max(8.,row.get("unknown_gain_upper",row["gain_upper"]))
                if b>split and upper*p*max(0.,b-split-self._effect(max(0.,now-split),90.,90.,b-split))>0.:
                    additive_attribution.append(('possible',split,b,p,upper,90.,90.))
        return unknown+onset_unknown,known+onset_known

    def _mist_onset_envelopes(self,now,rows,unvalidated_requests=None):
        unknown=0.;known=[]
        for row in rows:
            a,b=row["first_positive_at"]-row["seconds_upper"],row["first_positive_at"]
            length=(0. if row.get("kernel_refuted_at") else min((b-a)*row.get("fraction",1.),row.get("supported_seconds",0.)))
            if length>0.:
                known.append((a,a+length/row.get("fraction",1.),row.get("fraction",1.),row["gain_upper"],row["delay_s"],row["tau_s"]))
            start=a+length/row.get("fraction",1.);extra=b-start
            if extra>0.:
                remaining=max(8.,row.get("unknown_gain_upper",row["gain_upper"]))*row.get("fraction",1.)*max(0.,extra-self._effect(max(0.,now-start),90.,90.,extra))
                unknown+=remaining
                if unvalidated_requests is not None and remaining>0.:
                    matches=[c for c in getattr(self,'mist_commitments',[]) if c['enabled_at']==row['enabled_at']]
                    key=(row['enabled_at'],matches[-1]['generation'] if matches else None)
                    unvalidated_requests[key]=unvalidated_requests.get(key,0.)+remaining
        return unknown,known

    def mist_unvalidated_input_pending(self,now,fit=None):
        """Read the existing actual-request debt; receipts/time create no proof."""
        requests={}
        self._mist_pending_envelopes(now,fit,unvalidated_requests=requests)
        remaining=sum(requests.values())
        return dict(remaining_upper_RH=remaining,request_ids=tuple(requests)) if remaining>.1 else None

    def _mist_known_remaining(self,now,rows):
        return sum(g*p*max(0.,b-a-self._effect(max(0.,now-a),d,t,b-a)) for a,b,p,g,d,t in rows)

    def _mist_known_increment(self,now,h,rows):
        return sum(g*p*max(0.,self._effect(max(0.,now+h-a),d,t,b-a)-self._effect(max(0.,now-a),d,t,b-a))
                   for a,b,p,g,d,t in rows)

    def mist_upper_pending(self,now,fit=None):
        unknown,known=self._mist_pending_envelopes(now,fit)
        return unknown+self._mist_known_remaining(now,known)

    def _mist_current_net_proof(self,now,fit):
        proof=fit.get('mist_conditional_net_proof') if fit else None
        if (not isinstance(proof,dict) or not proof.get('available') or self._fit_untrusted(fit)
                or fit.get('mist_net_untrusted') or proof.get('generation')!=self.generation
                or tuple(proof.get('fit_identity',()))!=self._mist_fit_identity(fit)):
            return None
        horizon=proof.get('horizon_s',0.)
        age=now-proof['accepted_at']
        if (horizon<=0. or not 0.<=age<horizon
                or not self.environment_samples or now-self.environment_samples[-1][0]>3.
                or abs(self.environment_samples[-1][1]-proof['temperature_reference'])>fit.get('temperature_scope_c',2.)):
            return None
        current=dict(proof);current['horizon_s']=horizon-age
        return current

    def mist_admission_envelope(self,now,fit):
        # Unknown water is always outside the conditional NET decomposition.
        unknown,known=self._mist_pending_envelopes(now,fit)
        mass=self._mist_known_remaining(now,known);net=self._mist_current_net_proof(now,fit)
        if net is None:return dict(unknown=unknown,known_mass=mass,grid=[],rate=0.,horizon=0.)
        H=net['horizon_s'];rate=net['rate_upper_per_s']
        if rate>=0.:return dict(unknown=unknown,known_mass=mass,grid=[],rate=rate,horizon=H)
        # Monotone water response at right + decreasing NET at left bounds
        # every interior point. The final row closes ALL remaining tails.
        grid=[(H*(i+1)/64.,self._mist_known_increment(now,H*(i+1)/64.,known),rate*H*i/64.) for i in range(64)]
        return dict(unknown=unknown,known_mass=mass,grid=grid,rate=rate,horizon=H)

    def mist_admission_cost(self,envelope,fit,exposure,limit):
        trusted=min(max(0.,exposure),max(0.,limit))
        untrusted=max(0.,exposure-trusted)
        gain=fit['gain']+2.*fit.get('gain_standard_error',0.)
        H=envelope['horizon'];rate=envelope['rate']
        # At H, add the ENTIRE remaining known tail, with no further loss
        # credit. h=0 is explicit so loss never pays for unknown water.
        peak=max(0.,envelope['known_mass']+gain*trusted+rate*H)
        for h,known,net_left in envelope['grid']:
            peak=max(peak,known+gain*self._effect(h,fit['delay_s'],fit['tau_s'],trusted)+net_left)
        return envelope['unknown']+self.mist_uncertain_gain_upper(fit)*untrusted+peak

    def _mist_thermal_delta(self,first,now,pv):
        variants=[pv-first[1]];mismatch=0.
        reference=self._log_saturation_pressure(self.environment_samples[-1][1])
        for lag in (0.,10.,20.,30.,45.,60.):
            values=[];temperatures=[]
            for stamp,value in ((first[0],first[1]),(now,pv)):
                query=stamp-lag;before=[point for point in self.environment_samples if point[0]<=query]
                if not before:return None
                t,degree=before[-1]
                if t!=query:
                    after=next((point for point in self.environment_samples if point[0]>query),None)
                    if after is None or not 0.<after[0]-t<=3.:return None
                    degree+=(after[1]-degree)*(query-t)/(after[0]-t)
                temperatures.append(degree)
                values.append(value*math.exp(self._log_saturation_pressure(degree)-reference))
            variants.append(values[1]-values[0]);mismatch=max(mismatch,abs(temperatures[1]-temperatures[0]))
        return variants,mismatch

    def validate_misting(self,now,pv):
        """Prequential NET prediction, bounded thermal nuisance, frozen drift.

        The original fitted drift is conditional prediction, NOT independently
        measured ingress. No-input contradiction rejects; only new mature actual
        input can grant waveform authority. No humidity-based anchor selection.
        """
        if self.kind!="humidity":return
        fit=self.usable_fit(1)
        if fit is None or fit.get("reference_transfer"):
            self.mist_validation=[];return
        unavailable=("opposite_input" if any(d<0 and p>0 and b>now-180. for a,b,d,p,g in self.history)
                     or abs(self.pending_effect(now,-1))>.1 else
                     "temperature_motion" if not (self.quiet_environment(now) or self.regulating_environment(now)) else None)
        if unavailable:
            fit["mist_validation_status"]="unavailable_"+unavailable
            fit["mist_net_validation_available"]=False
            self.mist_validation=[];return
        conditional=fit.get('mist_conditional_net_proof')
        valid_conditional=bool(conditional and tuple(conditional.get('fit_identity',()))==self._mist_fit_identity(fit)
                               and conditional.get('generation')==self.generation)
        key=(self.generation,self._mist_fit_identity(fit),"shared_input_basis_v1",
             conditional['accepted_at'] if valid_conditional else None)
        points=getattr(self,"mist_validation",[])
        if points and points[-1][4]!=key:
            # A newly independently confirmed kernel owns its own proof; old
            # residual-buffer identity is not evidence against the new proof.
            points=[]
        elif points and not 0.<now-points[-1][0]<=3.:
            points=[]
            fit["mist_net_validation_available"]=False
        observed=points[-1][2] if points else 0.;possible=points[-1][3] if points else 0.
        lower_curve=points[-1][6] if points else 0.;upper_curve=points[-1][7] if points else 0.
        if points:
            stamp=points[-1][0]
            intervals=[(a,b,p) for a,b,d,p,g in self.history if d==1 and g==self.generation]
            def difference(rows,sigma):
                curve=self._mist_response_curve([stamp,now],rows,fit,sigma=sigma)
                return curve[1]-curve[0]
            observed+=difference(intervals,0.);lower_curve+=difference(intervals,-2.);upper_curve+=difference(intervals,2.)
            possible+=difference([(a,b,1.) for a,b,p in intervals],2.)
        original=fit.setdefault("identified_drift_per_s",fit["drift_per_s"])
        frozen=conditional['rate_center_per_s'] if valid_conditional else original
        points.append((now,pv,observed,possible,key,frozen,lower_curve,upper_curve))
        horizon=max(90.,fit["delay_s"]+5.*fit["tau_s"]+30.)
        points=[point for point in points if now-point[0]<=horizon];self.mist_validation=points
        fit["mist_validation_status"]="collecting_prequential_response"
        if len(points)<12 or now-points[0][0]<10.:return
        first=points[0];thermal=self._mist_thermal_delta(first,now,pv)
        if thermal is None:return
        delta,mismatch=thermal;delivered=max(0.,observed-first[2]);possible_delta=max(delivered,possible-first[3])
        lower=max(0.,lower_curve-first[6]);upper=max(0.,upper_curve-first[7])
        residuals=[v-frozen*(now-first[0]) for v in delta]
        residual=max(lower-max(residuals),min(residuals)-upper,0.)
        possible_upper=max(upper,possible-first[3])
        bounded_residual=max(lower-max(residuals),min(residuals)-possible_upper,0.)
        fit.update(later_prediction_residual=residual,later_prediction_span_s=now-first[0],
                   mist_validation_temperature_span=max(v for t,v in self.environment_samples if t>=first[0])-min(v for t,v in self.environment_samples if t>=first[0]))
        threshold=max(.5,.5*delivered,2.*fit.get("rmse",0.))
        if residual>threshold and bounded_residual<=threshold:
            fit["mist_validation_status"]="unavailable_input_observability"
            fit["mist_net_untrusted"]=True
            fit["mist_net_validation_available"]=False
            return
        if bounded_residual>threshold:
            fit.update(mist_net_untrusted=True,mist_net_rejected_at=now,
                mist_net_rejection_reason="Frozen conditional NET baseline no longer predicts raw/lag-bounded humidity",
                mist_validation_status="net_baseline_untrusted")
            # A changing leak is not proof of changed actuator gain. Do not
            # erase supported kernels, reprice old water, or grant new resource.
            self.warning="Mist net baseline changed; retaining supported input and ordinary raw feedback"
            return
        if valid_conditional:
            conditional['validated_at']=now
            fit['mist_net_validation_available']=True
    def validate_heating(self, now, pv, active_direction):
        if self.kind!="temperature":return
        fit=self.fits.get(1)
        if fit is None or self._fit_untrusted(fit) or active_direction<0:
            self.heat_validation=[]
            return
        key=(self.generation,fit.get("fitted_at"),fit["gain"],fit["drift_per_s"])
        history=self.heat_validation
        if history and (history[-1][4]!=key or not 0<now-history[-1][0]<=10.):history=[]
        expected=effect=0.
        if history:
            stamp=history[-1][0]
            dose=sum(fit["gain"]*p*(self._effect(max(0.,now-a),fit["delay_s"],fit["tau_s"],b-a)
                -self._effect(max(0.,stamp-a),fit["delay_s"],fit["tau_s"],b-a))
                for a,b,d,p,g in self.history if d==1 and p>0 and g==self.generation)
            expected=history[-1][2]+dose+fit["drift_per_s"]*(now-stamp)
            effect=history[-1][3]+dose
        history.append((now,pv,expected,effect,key))
        history=[point for point in history if now-point[0]<=65.]
        self.heat_validation=history
        if len(history)<30 or now-history[0][0]<55.:return
        first=history[0]
        delivered=effect-first[3]
        if delivered<.3:return
        residual=pv-first[1]-(expected-first[2])
        fit.update(validation_residual= residual,validation_span_s=now-first[0])
        if abs(residual)>max(.3,.5*delivered):
            fit.update(prediction_rejected=True,rejected_at=now,
                       rejection_reason="Later ordinary heater output no longer predicts temperature")
            self.warning="Heating prediction changed; retaining ordinary feedback"

    def transfer_warm_reference(self, now, pv, target):
        current=self.fits.get(1)
        if current is not None and not current.get("reference_transfer"):
            return  # Historical priors never replace measured local evidence.
        if current is not None:
            current.update(evidence_kind="historical_prior",gain_identified=False,
                           prediction_validated=False,source_temperature=40.,source_target=70.)
        if current is not None and current.get("reference_transfer") and current.get("reference_revision",1)<2:
            # The complete 95% approach showed a ~82% plateau at ~16% output.
            # Reconcile the provisional response with that observed balance;
            # the former conservative gain inflated unspent mist prediction.
            current["gain"]=.8*WARM_MIST_REFERENCE["gain"]
            current["reference_revision"]=2
            self.models[(self.generation,1)]=current
        if (self.kind!="humidity" or self.reference_attempted or not self.environment_samples
                or target<80. or not 55.<=pv<=98.
                or abs(self.environment_samples[-1][1]-WARM_MIST_REFERENCE["temperature"])>1.5):
            return
        existing=self.fits.get(1)
        if existing is not None and existing["gain"]<=2.*WARM_MIST_REFERENCE["gain"]:
            return
        self.reference_attempted=True
        # Conservatively increase predicted dose/tail before entering an
        # unvalidated higher range. Never erase already delivered mist history.
        fit=dict(WARM_MIST_REFERENCE,gain=.8*WARM_MIST_REFERENCE["gain"],
                 tau_s=24.,drift_per_s=-.14,reference_transfer=True,
                 transferred_at=now,transfer_pv=pv,reference_revision=2,
                 evidence_kind="historical_prior",gain_identified=False,prediction_validated=False,
                 source_temperature=40.,source_target=70.)
        self.fits[1]=fit
        self.models[(self.generation,1)]=fit
        self.pilot=None
        self.warning=""

    def observe_environment(self, now, temperature):
        if isinstance(temperature, bool) or not isinstance(temperature, (int, float)) or not math.isfinite(temperature):
            return
        history = self.environment_samples
        if history and now < history[-1][0]:
            return  # A stale callback cannot erase newer actual thermal history.
        if history and now == history[-1][0]:
            history[-1] = (now, float(temperature))
        else:
            history.append((now, float(temperature)))
        self.environment_samples = [(t, v) for t, v in history if now - t <= 900.]
        self._scope_temperature(now)

    def quiet_environment(self, now):
        points = self._environment_window(now)
        return (len(points)>=30 and points[-1][0]-points[0][0]>=60.
                and max(v for t,v in points)-min(v for t,v in points)<=1.
                and abs(points[-1][1]-points[0][1])<=.6)

    def regulating_environment(self, now):
        # A bounded heater cycle can exceed the quiet-fit gate. Qualification
        # still requires continuous observations and no sustained thermal ramp;
        # callers must test raw RH AND every plausible lagged vapor proxy.
        points=self._environment_window(now)
        return bool(len(points)>=40 and points[-1][0]-points[0][0]>=85.
                    and max(v for _,v in points)-min(v for _,v in points)<=2.
                    and abs(points[-1][1]-points[0][1])<=.6)

    def _environment_window(self, now):
        points = [(t, v) for t, v in self.environment_samples if 0 <= now-t <= 90.]
        if (not points or now-points[-1][0] > 3.
                or any(not math.isfinite(t) or not math.isfinite(v) or not 0. <= v <= 200.
                       for t, v in points)
                or any(not 0 < b[0]-a[0] <= 3. for a, b in zip(points, points[1:]))):
            return []
        return points

    def compensation_ready(self, now):
        points = self._environment_window(now)
        return (len(points) >= 20 and points[-1][0]-points[0][0] >= 45.
                and max(v for _, v in points)-min(v for _, v in points) <= 10.)

    @staticmethod
    def _log_saturation_pressure(temperature):
        """ASHRAE liquid-water equation, Pa, restricted to 0..200 C.

        Coefficients verified against PsychroLib GetSatVapPres:
        https://psychrometrics.github.io/psychrolib/_modules/psychrolib.html
        Used only as a fitted nuisance feature, never to replace measured RH.
        """
        if not math.isfinite(temperature) or not 0. <= temperature <= 200.:
            raise ValueError("Temperature is outside the liquid-water fit range")
        kelvin = temperature + 273.15
        return (-5800.2206/kelvin + 1.3914993 - .048640239*kelvin
                + .000041764768*kelvin**2 - .000000014452093*kelvin**3
                + 6.5459673*math.log(kelvin))

    def set_regime(self, target):
        if self.pilot is not None and self.command_target is not None and target != self.command_target:
            self.pilot["target_changed"] = True
        self.command_target = float(target)
        band = 5. if self.kind == "temperature" else 10.
        if self.regime_target is not None and abs(target - self.regime_target) > band:
            for direction, fit in self.fits.items():
                self.models[(self.generation, direction)] = fit
            self.generation += 1
            self.fits = {}
            if self.pilot is not None and self.pilot.get("normal_output_observation"):
                self.pilot=None  # Statistical window changes; physical history does not.
            self.regime_target = float(target)
        elif self.regime_target is None:
            self.regime_target = float(target)
        self.unknown_directions = ({-1, 1} if self.kind == "humidity" else {-1})

    def retry_unconfirmed(self):
        """Explicit Start re-arms retries, without erasing unspent physical dose."""
        if self.pilot is not None:
            self.pilot["clean_retries"] = 0
            self.pilot["unsupported"] = False
            self.warning = "Response is unconfirmed; observing before retrying"

    def _old_response_settled(self, now):
        pilot = self.pilot
        age = now - pilot["off_time"]
        if age < 180:
            return False
        if age >= 900:
            return True
        samples = [(t, v) for t, v in pilot["samples"] if now - (pilot["start"] + t) <= 60]
        if len(samples) < 12 or samples[-1][0] - samples[0][0] < 45:
            return False
        mean_t = sum(t for t, _ in samples) / len(samples)
        mean_pv = sum(v for _, v in samples) / len(samples)
        denominator = sum((t - mean_t) ** 2 for t, _ in samples)
        rate = sum((t - mean_t) * (v - mean_pv) for t, v in samples) / denominator
        return abs(rate) <= (.002 if self.kind == "temperature" else .005)

    def transition(self, direction, now, pv):
        epoch=getattr(self,"mist_acquisition_epoch",None)
        if direction>0 and self.kind=="humidity" and epoch is not None and not epoch.get("closed"):
            epoch["attempts"]+=1
        verification=getattr(self,"mist_verification",None)
        if direction>0 and self.kind=="humidity" and verification is not None and not verification.get("closed"):
            verification["attempts"]+=1
        old_dry_fit = self.fits.get(-1)
        observation = self.last_observation
        if (self.kind=="temperature" and self.pilot is None and direction==0
                and (self.fits.get(1) is None or self._fit_untrusted(self.fits[1]))
                and observation is not None and observation[1]==1 and observation[2]>0):
            points=[(t,value) for t,value in self.motion_samples if now-t<=180.]
            if len(points)>=12:
                start=points[0][0]
                doses=[(max(start,a),b,p) for a,b,d,p,g in self.history
                       if d==1 and g==self.generation and p>0 and b>start]
                self.pilot=dict(direction=1,start=start,start_pv=points[0][1],phase="observe",off_time=now,
                    samples=[(t-start,value) for t,value in points],identifiable=True,
                    reported_power_s=sum((b-a)*p for a,b,p in doses),
                    power_samples=sum(any(a<=t<=b for a,b,p in doses) for t,value in points),
                    next_fit_at=now+60.,unsupported=False,allowed_samples=0,total_samples=0,
                    generation=self.generation,target=self.regime_target,pulse_start=start,
                    allowed_history=[],fit_start=start,last_disallowed=None,last_allowed=now,
                    fallback=False,clean_retries=0,clean_window=False,normal_output_observation=True)
        if (self.kind=="humidity" and self.pilot is None and direction==0
                and self.fits.get(1) is not None and observation is not None
                and observation[1]==1 and observation[2]>0):
            points=[(t,v) for t,v in self.motion_samples if now-t<=180.]
            if len(points)>=12:
                start=points[0][0]
                doses=[(max(start,a),b,p) for a,b,d,p,g in self.history
                       if d==1 and g==self.generation and p>0 and b>start]
                self.pilot=dict(direction=1,start=start,start_pv=points[0][1],phase="observe",off_time=now,
                    samples=[(t-start,v) for t,v in points],identifiable=True,
                    reported_power_s=sum((b-a)*p for a,b,p in doses),
                    power_samples=sum(any(a<=t<=b for a,b,p in doses) for t,v in points),
                    next_fit_at=now+15.,unsupported=False,allowed_samples=0,total_samples=0,
                    generation=self.generation,target=self.regime_target,pulse_start=start,
                    allowed_history=[],fit_start=start,last_disallowed=None,last_allowed=now,
                    fallback=False,clean_retries=0,clean_window=False,
                    normal_output_observation=not self._fit_untrusted(self.fits.get(1)),
                    prediction_only_observation=not getattr(self,"mist_shape_unconfirmed",False),
                    off_baseline_samples=[(t,v) for t,v in points if observation[0]-45.<=t<=observation[0]])
        if (self.kind == "humidity" and self.pilot is None and direction == 0
                and ((old_dry_fit is not None and self._fit_untrusted(old_dry_fit))
                     or old_dry_fit is None and self.drying_feedback_observed(now, pv))
                and observation is not None and observation[1] == -1 and observation[2] > 0):
            points = [(t, value) for t, value in self.motion_samples if now-t <= 180.]
            if len(points) >= 12:
                start = points[0][0]
                doses = [(max(start, a), b, power) for a, b, d, power, g in self.history
                         if d == -1 and g == self.generation and power > 0 and b > start]
                self.pilot = dict(direction=-1, start=start, start_pv=points[0][1],
                    phase="observe", off_time=now, samples=[(t-start, value) for t, value in points],
                    identifiable=True, reported_power_s=sum((b-a)*p for a, b, p in doses),
                    power_samples=sum(any(a <= t <= b for a, b, _ in doses) for t, _ in points),
                    next_fit_at=now+15., unsupported=False, allowed_samples=0, total_samples=0,
                    generation=self.generation, target=self.regime_target, pulse_start=start,
                    allowed_history=[], fit_start=start, last_disallowed=None, last_allowed=now,
                    fallback=False, clean_retries=0, clean_window=False, reacquiring=True)
                self.warning = "Drying response changed; observing normal output changes"
        if self.pilot is not None:
            if direction == 0 and self.pilot["phase"] == "pulse":
                self.pilot.update(phase="observe", off_time=now)
            elif direction == self.pilot["direction"] and self.pilot["phase"] == "observe":
                # A bounded fallback pulse is another dose in the SAME causal
                # history, not a new experiment to which an old tail is aliased.
                self.pilot.update(phase="pulse", pulse_start=now, off_time=None,
                                  unsupported=False, fallback=True, pulse_has_power=False)
                self.pilot["pulse_count"] = self.pilot.get("pulse_count", 1) + 1
                if self.pilot.get("clean_window"):
                    self.pilot["clean_retries"] = self.pilot.get("clean_retries", 0) + 1
                if not self.pilot["identifiable"]:
                    self.pilot.update(samples=[(now - self.pilot["start"], pv)],
                                      allowed_history=[], identifiable=True)
            return
        if direction in self.unknown_directions and (direction not in self.fits or
                self.kind=="humidity" and direction>0 and (self._fit_untrusted(self.fits.get(1))
                    or self.fits.get(1,{}).get("reference_transfer"))):
            feedback=getattr(self,"last_feedback_observation",None)
            fresh_mist=bool(self.kind=="humidity" and direction>0 and feedback is not None
                            and len(feedback)==5 and feedback[1] and 0<=now-feedback[0]<=3.
                            and feedback[2]==self.generation and feedback[3]==self.command_target)
            origin=feedback[0] if fresh_mist else now
            initial_pv=feedback[4] if fresh_mist else pv
            self.pilot = dict(direction=direction, start=origin, start_pv=initial_pv,
                              phase="pulse", off_time=None, samples=[(0., initial_pv)],
                              identifiable=True, reported_power_s=0., power_samples=0,
                              next_fit_at=None, unsupported=False, allowed_samples=0, total_samples=0,
                              generation=self.generation, target=self.regime_target,
                              pulse_start=now, allowed_history=[], fit_start=origin,
                              last_disallowed=None, last_allowed=origin if fresh_mist else None, fallback=False,
                              clean_retries=0, clean_window=False, pulse_count=1,
                              powered_pulse_count=0, pulse_has_power=False)
            if fresh_mist:
                self.pilot["off_baseline_samples"]=[(t,v) for t,v in self.motion_samples
                    if origin-45.<=t<=origin]
            self.warning = ""

    @staticmethod
    def _effect(t, delay, tau, length):
        def integral(s):
            return 0. if s <= 0 else s - tau * (1 - math.exp(-s / tau))
        return integral(t - delay) - integral(t - delay - length)

    @staticmethod
    def _solve(matrix, vector):
        rows = [list(row) + [value] for row, value in zip(matrix, vector)]
        n = len(rows)
        for col in range(n):
            pivot = max(range(col, n), key=lambda i: abs(rows[i][col]))
            if abs(rows[pivot][col]) < 1e-10:
                return None
            rows[col], rows[pivot] = rows[pivot], rows[col]
            scale = rows[col][col]
            rows[col] = [value / scale for value in rows[col]]
            for i in range(n):
                if i != col:
                    scale = rows[i][col]
                    rows[i] = [a - scale * b for a, b in zip(rows[i], rows[col])]
        return [row[-1] for row in rows]

    def _dose_curve(self, times, intervals, delay, tau):
        """Integrated delayed first-order response to actual zero-order doses.

        Merge dose edges with observation times once per candidate; work scales
        linearly with a bounded history, not observations 脳 every past sample.
        """
        events = {}
        for start, end, fraction in intervals:
            events[start + delay] = events.get(start + delay, 0.) + fraction
            events[end + delay] = events.get(end + delay, 0.) - fraction
        events = sorted(events.items())
        if not events:
            return [0.] * len(times)
        clock = min(times[0], events[0][0])
        current = filtered = total = 0.
        index, result = 0, []
        def advance(end):
            nonlocal clock, filtered, total
            dt = max(0., end - clock)
            decay = -math.expm1(-dt / tau)
            total += current * dt + (filtered - current) * tau * decay
            filtered += (current - filtered) * decay
            clock = end
        for stamp in times:
            while index < len(events) and events[index][0] <= stamp:
                advance(events[index][0])
                current += events[index][1]
                index += 1
            advance(stamp)
            result.append(total)
        return result

    def _fit(self, pilot):
        if self.kind == "humidity":
            return self._fit_humidity(pilot)
        return self._fit_thermal(pilot)

    def _mist_onset_functional_bounds(self,times,weights,intervals,model):
        """Exact interval bound for a fixed response linear functional.

        Startup power can be ANY function in [0,1], not a chosen constant
        fraction or fitted hidden input. Preserve each physical interval's
        shared response across sample times before taking its extrema.
        """
        lower=upper=scale=0.
        for a,b,p in intervals:
            for start,end,power,kernel,fixed in self._mist_input_parts(model,a,b,p):
                gain,delay,tau=kernel['gain'],kernel['delay_s'],kernel['tau_s']
                cuts=sorted({start,end}|{t-delay for t in times if start<t-delay<end})
                for left,right in zip(cuts,cuts[1:]):
                    active=[(t,w) for t,w in zip(times,weights) if w and t-delay>=right]
                    A=math.fsum(w for t,w in active)
                    D=math.fsum(w*math.exp(-(t-delay-right)/tau) for t,w in active)
                    # q(s)=A-D*exp((s-right)/tau). Right anchoring keeps
                    # exponentials <=1 even on a long retained history.
                    points=[left,right]
                    if A and D and A/D>0.:
                        root=right+tau*math.log(A/D)
                        if left<root<right:points.insert(1,root)
                    for first,last in zip(points,points[1:]):
                        integral=(A*(last-first)+D*tau*math.exp((last-right)/tau)*math.expm1(-(last-first)/tau))
                        value=gain*power*integral
                        if A-D*math.exp(((first+last)/2.-right)/tau)<0.:lower+=value
                        else:upper+=value
                scale+=abs(gain*power)*(end-start)*math.fsum(abs(w) for w in weights)
        allowance=1e-10*scale
        return min(0.,lower)-allowance,max(0.,upper)+allowance

    @staticmethod
    def _mist_family_derivative(info,stamp):
        if info['base']=='quadratic':
            span=info['span'];derivative=[0.,1./span,2.*(stamp-info['origin'])/(span*span)]
        else:
            tau=float(info['base'].split('_')[1])
            derivative=[0.,-math.exp(-(stamp-info['origin'])/tau)/tau]
        for projection,scale in info['transforms']:
            derivative.append(-sum(a*b for a,b in zip(derivative,projection))/scale)
        return derivative

    def _fixed_mist_execution_candidate(self,fit,times,raw,train,families,intervals,generation,*,bridge=None):
        """Supplemental fixed-kernel prediction, never another gain fit.

        New means outside the ORIGINAL accepted TRAIN/request support. A new
        mature actual pulse may lie inside supplemental TRAIN; the subsequent
        heldout observations only accept/reject its frozen predictor.
        """
        proof_generation=(bridge['archive_generation'] if bridge is not None else self.generation)
        if (self.kind!='humidity' or generation!=self.generation or self._fit_untrusted(fit)
                or fit.get('reference_transfer') or fit.get('validation_kind')!='chronological_heldout'
                or self._qualified_mist_request_in_generation(fit,proof_generation) is None):return None
        cutoff=fit.get('training_end');identity=self._mist_fit_identity(fit)
        if not isinstance(cutoff,(int,float)):return None
        verification=getattr(self,'mist_verification',None)
        if verification is not None and not verification.get('closed'):cutoff=max(cutoff,verification['opened_at'])
        epoch=getattr(self,'mist_acquisition_epoch',None)
        if epoch is not None and not epoch.get('closed'):cutoff=max(cutoff,epoch['opened_at'])
        supported={tuple(row) for row in fit.get('mist_supplemental_request_ids',[])}
        if bridge is not None:
            supported.update(tuple(row) for row in bridge.get('supported_ids',[]))
            if bridge.get('validation'):cutoff=max(cutoff,bridge['validation']['at'])
        originals=fit['mist_waveform_proof']['requests']
        supported.update((r['enabled_at'],r['off_at'],proof_generation) for r in originals)
        records=[];fresh=[]
        for r in getattr(self,'mist_request_records',[]):
            if r[4]!=generation or (r[0],r[1],r[4]) in supported or r[1]<=cutoff:continue
            actual=[(max(a,r[0]),min(b,r[1]),p) for a,b,p in intervals if min(b,r[1])>max(a,r[0])]
            if (not actual or min(a for a,b,p in actual)+fit['delay_s']<times[0]
                    or max(b for a,b,p in actual)+fit['delay_s']+2.*fit['tau_s']>times[train-1]):continue
            records.append(r)
            fresh.extend((max(a,cutoff),b,p) for a,b,p in actual if b>cutoff)
        if not fresh:return None
        power=sum((b-a)*p for a,b,p in fresh)
        full=self._mist_response_curve(times,intervals,fit)
        new=self._mist_response_curve(times,fresh,fit)
        common=[a-b for a,b in zip(full,new)]
        values_fixed=[y-x for y,x in zip(raw,full)]
        values_null=[y-x for y,x in zip(raw,common)]
        best={}
        for hypothesis,values in (('fixed',values_fixed),('null',values_null)):
            for label,basis,derivatives,matrix,info in families:
                size=len(basis[0]);beta=self._solve(matrix,[sum(row[i]*v for row,v in zip(basis[:train],values[:train])) for i in range(size)])
                if beta is None or abs(sum(a*b for a,b in zip(beta,derivatives)))>.25:continue
                error=[v-sum(a*b for a,b in zip(row,beta)) for row,v in zip(basis,values)]
                mse=sum(v*v for v in error[:train])/train;score=mse*train/(train-size)
                if hypothesis not in best or score<best[hypothesis]['score']:
                    best[hypothesis]=dict(score=score,mse=mse,label=label,basis=basis,matrix=matrix,beta=beta,error=error,info=info)
        if len(best)!=2:return None
        selected=best['fixed'];null=best['null'];basis=selected['basis'];matrix=selected['matrix'];size=len(basis[0])
        curve=[v/fit['gain'] for v in new]
        projection=self._solve(matrix,[sum(row[i]*v for row,v in zip(basis[:train],curve[:train])) for i in range(size)])
        if projection is None:return None
        innovation=[v-sum(a*b for a,b in zip(row,projection)) for row,v in zip(basis,curve)]
        ee=sum(v*v for v in innovation[:train]);mean=sum(curve[:train])/train
        ratio=ee/max(1e-12,sum((v-mean)**2 for v in curve[:train]))
        rmse=math.sqrt(selected['mse']);stderr=math.sqrt(sum(v*v for v in selected['error'][:train])/max(1,train-size-1)/max(1e-12,ee))
        hold=sum(v*v for v in selected['error'][train:])/(len(times)-train)
        null_hold=sum(v*v for v in null['error'][train:])/(len(times)-train)
        diagnostics=dict(at=times[-1],fit_identity=identity,new_input_s=power,
            TRAIN_EE=ee,contrast=ratio,TRAIN_SE=stderr,signal=fit['gain']*power,TRAIN_RMSE=rmse,
            heldout_RMSE=math.sqrt(hold),null_heldout_RMSE=math.sqrt(null_hold),fixed_family=selected['label'],null_family=null['label'],
            null_TRAIN_RMSE=math.sqrt(null['mse']),TRAIN_relative_pass=(selected['mse']<=.65*null['mse']))
        if bridge is None:self.last_fixed_mist_execution_diagnostics=diagnostics
        else:
            self.last_mist_bridge_diagnostics=diagnostics
            # A genuine identifiable fixed-vs-null failure can veto the local
            # transfer in either direction. No alternative gain is installed.
            response_values=values_null
            beta=self._solve(matrix,[sum(row[i]*v for row,v in zip(basis[:train],response_values[:train])) for i in range(size)])
            if beta is not None and ee>=.01:
                residual=[v-sum(a*b for a,b in zip(row,beta)) for row,v in zip(basis,response_values)]
                coefficient=sum(a*b for a,b in zip(innovation[:train],residual[:train]))/ee
                errors=[v-coefficient*x for v,x in zip(residual,innovation)]
                se=math.sqrt(sum(v*v for v in errors[:train])/max(1,train-size-1)/ee)
                if (abs(coefficient-fit['gain'])>3.*math.hypot(se,fit.get('gain_standard_error',0.))
                        and hold>.25**2 and hold>null_hold/.9
                        and max(abs(v) for v in selected['error'][train:])>.5):
                    bridge['refuted']=True
                    bridge['refutation']=dict(at=times[-1],coefficient=coefficient,SE=se,
                        actual_intervals=fresh,kind='current_local_fixed_vs_frozen_null')
        # Fixed-kernel conditional prediction does not re-identify its gain.
        # Keep relative contrast diagnostic; absolute innovation/SNR and frozen
        # heldout comparisons still bound this actual execution domain.
        if not (ee>=.01 and fit['gain']>=3.*stderr
                and fit['gain']*power>=max(.2,6.*rmse) and rmse<=.25
                and selected['mse']<=.65*null['mse'] and hold<=.25**2 and hold<=.9*null_hold):return None
        ids={(r[0],r[1],r[4]) for r in records}
        executions=[dict(r) for r in getattr(self,'mist_request_execution_records',[])
                    if r.get('complete') and (r['enabled_at'],r['off_at'],r['generation']) in ids]
        span=times[-1]-times[train]
        _,known=self._mist_pending_envelopes(times[-1],fit)
        horizon=min(span,max([8.,fit['delay_s']+fit['tau_s']]+[d+t for a,b,p,g,d,t in known]))
        error_bound=max(.1,2.*rmse,2.*math.sqrt(hold),max(abs(v) for v in selected['error'][train:]))
        groups={}
        for a,b,p in intervals:
            for first,last,fraction,kernel,fixed in self._mist_input_parts(fit,a,b,p):
                key=(kernel['delay_s'],kernel['tau_s'],kernel.get('gain_standard_error',0.),kernel['gain'],kernel.get('until'),tuple(kernel.get('source_identity',())))
                groups.setdefault(key,[]).append((first,last,fraction))
        uncertainty_projection=[]
        for (delay,tau,se,gain,until,source_identity),rows in groups.items():
            if se<=0.:continue
            effect=self._dose_curve(times,rows,delay,tau)
            beta=self._solve(matrix,[sum(row[i]*v for row,v in zip(basis[:train],effect[:train])) for i in range(size)])
            if beta is None:return None
            uncertainty_projection.append((2.*se,beta))
        rates=[];centers=[]
        for stamp in (times[-1],times[-1]+horizon):
            derivative=self._mist_family_derivative(selected['info'],stamp)
            center=sum(a*b for a,b in zip(derivative,selected['beta']));centers.append(center)
            rates.append(center+sum(se*abs(sum(a*b for a,b in zip(derivative,beta))) for se,beta in uncertainty_projection))
        net=dict(available=True,fit_identity=identity,generation=generation,accepted_at=times[-1],validated_at=times[-1],
            horizon_s=horizon,validation_span_s=span,rate_center_per_s=centers[0],
            rate_upper_per_s=max(rates)+error_bound/max(1e-12,horizon),error_bound_RH=error_bound,
            temperature_reference=self.environment_samples[-1][1],kind='conditional_fixed_kernel_NET_NOT_measured_ingress')
        return dict(at=times[-1],fit_identity=identity,generation=generation,target=self.command_target,
            training_start=times[0],training_end=times[train-1],records=records,actual_intervals=fresh,
            executions=executions,maximum_input_s=max(r[3] for r in records),NET=net,
            diagnostics=dict(diagnostics),observed_pv_range=[min(raw),max(raw)])

    def _accept_fixed_mist_execution(self,now,candidate):
        fit=self.fits.get(1)
        if (not candidate or fit is None or self._fit_untrusted(fit) or candidate['generation']!=self.generation
                or tuple(candidate['fit_identity'])!=self._mist_fit_identity(fit)
                or candidate['target']!=self.command_target or not 0.<=now-candidate['at']<=3.):return None
        identity=self._mist_fit_identity(fit)
        previous_net=fit.get('mist_conditional_net_proof')
        if (candidate['NET'].get('accepted_at')!=candidate['at']
                or isinstance(previous_net,dict) and tuple(previous_net.get('fit_identity',()))==identity
                    and candidate['at']<=previous_net.get('accepted_at',float('-inf'))):return None
        retained_limit=self.mist_input_authority(fit)
        fit['mist_prediction_proof']=dict(kind='fixed_kernel_chronological_execution_validation',available=True,
            fit_identity=identity,generation=self.generation,validated_at=now,max_input_s=max(retained_limit,candidate['maximum_input_s']),
            training_end=candidate['training_end'],actual_intervals=candidate['actual_intervals'],
            conditional_prediction_only=True,independently_gain_identified=False)
        existing=fit.get('mist_execution_proof',{})
        rows=list(existing.get('requests',[])) if tuple(existing.get('fit_identity',()))==identity else []
        ids={(r['enabled_at'],r['off_at'],r['generation']) for r in rows}
        rows.extend(r for r in candidate['executions'] if (r['enabled_at'],r['off_at'],r['generation']) not in ids)
        if rows:fit['mist_execution_proof']=dict(kind='conditional_request_timing_domain',fit_identity=identity,
            generation=self.generation,validated_at=now,requests=rows[-256:],independently_gain_identified=False)
        supported={tuple(r) for r in fit.get('mist_supplemental_request_ids',[])}
        supported.update((r[0],r[1],r[4]) for r in candidate['records'])
        fit['mist_supplemental_request_ids']=sorted(supported)[-256:]
        fit['mist_conditional_net_proof']=dict(candidate['NET']);fit['mist_net_untrusted']=False
        self._support_mist_request_history(fit,candidate['records'],now)
        verification=getattr(self,'mist_verification',None)
        if verification is not None and not verification.get('closed'):
            verification.update(closed=True,verified_at=now)  # costs retained
        if self.pilot is not None and self.pilot.get('direction')==1:
            self._schedule_mist_observation_fit(now,self.pilot,self.pilot.get('normal_output_observation',False),False)
        return identity

    def _schedule_mist_observation_fit(self,now,pilot,normal,regular_attempt):
        base=120. if normal else 15.
        if self.kind!='humidity' or pilot.get('direction')!=1:
            pilot['next_fit_at']=now+base
            return
        if regular_attempt or pilot.get('next_kernel_fit_at') is None:
            pilot['next_kernel_fit_at']=now+base
        due=pilot['next_kernel_fit_at']
        fit=self.fits.get(1);proof=fit.get('mist_conditional_net_proof') if fit else None
        if (self.mist_prediction_confident(fit) and isinstance(proof,dict) and proof.get('available')
                and proof.get('generation')==self.generation
                and tuple(proof.get('fit_identity',()))==self._mist_fit_identity(fit)):
            remaining=proof.get('horizon_s',0.)-(now-proof['accepted_at'])
            due=min(due,now+max(15.,max(0.,remaining)/2.))
        pilot['next_fit_at']=due

    def _note_mist_fit_gate(self,at,fit,checks):
        """Record which acceptance gate failed; selection and gates are unchanged."""
        self.last_mist_fit_gate=dict(at=at,failed=[name for name,passed in checks.items() if not passed],
            gain=fit.get('gain'),standard_error=fit.get('gain_standard_error'),rmse=fit.get('rmse'))

    def _mist_larger_far_floor(self,start,end,delay,tau):
        """Smallest larger far dose whose response reaches this span, else None."""
        s=getattr(self,'mist_feedback_service',None)
        return min((r['dose_s'] for r in (s['records'] if isinstance(s,dict) else []) if r.get('far_lane')
            and r.get('enabled_at') is not None and r.get('dose_s',0.)>r.get('quantum',float('inf'))
            and r['enabled_at']+delay<=end and r.get('off_at',end)+delay+2.*tau>start),default=None)

    def _fit_humidity(self, pilot, *, _bridge=None):
        """Fit local RH response without using validation outcomes to select it.

        Temperature is nuisance information, not a replacement feedback signal.
        All transforms and candidate choices use the first 80% of elapsed time;
        the final 20% can only accept or reject that already selected candidate.
        """
        if _bridge is None:
            self.last_fit_candidate = None
            self.last_fixed_mist_execution_candidate=None
        samples = pilot["samples"]
        length = pilot["reported_power_s"]
        origin = pilot.get("start", 0.)
        # Mist can have a clear quantized response from subsecond actual doses.
        # Preserve contrast, signal-to-noise, maturity and chronological proof
        # below; absolute powered time is not evidence of identifiability.
        minimum_power = 0. if pilot["direction"] > 0 else 1.5
        if len(samples) < 25 or length <= 0. or length < minimum_power or pilot["power_samples"] < (1 if pilot["direction"]>0 else 2):
            return None
        environment = self.environment_samples
        if not environment or not self.compensation_ready(origin + samples[-1][0]):
            return None
        window=(900. if pilot["direction"]>0 and pilot.get("prediction_only_observation") else 300.)
        cutoff = max(samples[-1][0]-window, pilot.get("fit_start", origin)-origin,
                     environment[0][0]+20.-origin)
        if _bridge is not None:
            cutoff=max(cutoff,_bridge['reserved_at']-180.-origin)
        if pilot["direction"]>0:
            cutoff=max([cutoff]+[b+180.-origin for a,b,d,p,g in self.history if d<0 and p>0])
        samples = [(t, v) for t, v in samples if t >= cutoff]
        if self.temperature_fit_floor is not None:
            samples = [(t,v) for t,v in samples if origin+t >= self.temperature_fit_floor]
        if (len(samples) < 25 or samples[-1][0]-samples[0][0] < 50.
                or any(not math.isfinite(t) or not math.isfinite(v) or not .1 < v < 99.9 for t, v in samples)
                or any(b[0] <= a[0] for a, b in zip(samples, samples[1:]))):
            return None
        if len(samples) > 161:
            samples = [samples[round(i*(len(samples)-1)/160)] for i in range(161)]
        times = [origin+t for t, _ in samples]
        y = [v for _, v in samples]
        feedback_y=list(y)
        n = len(y)
        boundary = times[0]+.8*(times[-1]-times[0])
        train = sum(stamp <= boundary for stamp in times)
        if train < 20 or n-train < 5 or times[-1]-times[train] < 8.:
            return None
        span = times[train-1]-times[0]
        x = [(stamp-times[0])/span for stamp in times]
        thermal_features = []
        measured_temperatures = None
        for lag in (0., 10., 20.):
            values, index = [], 0
            for stamp in times:
                query = stamp-lag
                while index+1 < len(environment) and environment[index+1][0] <= query:
                    index += 1
                before, temperature = environment[index]
                if not math.isfinite(temperature) or not 0. <= temperature <= 200. or query < before:
                    return None
                if query == before:
                    values.append(temperature)
                else:
                    if index+1 >= len(environment):
                        return None
                    after, next_temperature = environment[index+1]
                    if (not 0 < after-before <= 3. or query > after
                            or not math.isfinite(next_temperature) or not 0. <= next_temperature <= 200.):
                        return None
                    values.append(temperature+(next_temperature-temperature)*(query-before)/(after-before))
            if lag == 0.:
                measured_temperatures = list(values)
            reference = sum(values[:train])/train
            log_reference = self._log_saturation_pressure(reference)
            inverse_pressure = [math.exp(log_reference-self._log_saturation_pressure(v)) for v in values]
            thermal_features.append((f"inverse_psat_{lag:g}s", inverse_pressure, 1e-6))
            thermal_features.append((f"temperature_{lag:g}s", values, .01))
        direction = pilot["direction"]
        if _bridge is not None:
            archive=self._mist_bridge_fit(_bridge)
            if archive is None or any(abs(t-archive['temperature_reference'])>archive.get('temperature_scope_c',2.)
                    for t in measured_temperatures):return None
        if direction>0 and any(d<0 and p>0 and b>times[0]-180. and a<times[-1]
                               for a,b,d,p,g in self.history):
            return None  # Do not fit pump correction/tails as mist response.
        generation = pilot.get("generation", self.generation)
        intervals = [(a, b, power) for a, b, d, power, g in self.history
                     if d == direction and g == generation and power > 0]
        if _bridge is not None:
            requests=_bridge['requests']
            permitted=[r for r in requests if r.get('enabled_at') is not None and r.get('off_at') is not None]
            # Unmodeled earlier water is not assigned the archived kernel.
            if any(d==1 and p>0. and not any(r['generation']==g and r['enabled_at']<=a and b<=r['off_at'] for r in permitted)
                    for a,b,d,p,g in self.history):return None
            intervals=[(a,b,p) for a,b,p in intervals if any(r['enabled_at']<=a and b<=r['off_at'] for r in permitted)]
            if not intervals:return None
        if not intervals:
            if self.history:
                return None  # Earlier contexts are not a new calibration dose.
            intervals = [(origin, origin+length, 1.)]
        actual_intervals_for_verification=list(intervals)
        fixed_prior_intervals=[];fixed_prior_identity=None;fixed_prior_lineage=[]
        prior=self.fits.get(1) if _bridge is None and direction>0 and generation==self.generation else None
        if prior is not None:
            earliest_input=min(a for a,b,p in intervals)
            fixed_prior_lineage=[dict(row) for row in prior.get("fixed_prior_kernel_lineage",[]) if row["until"]>=earliest_input]
            if self.mist_prediction_confident(prior):
                until=prior.get("fitted_at",times[-1])
                if not fixed_prior_lineage or until>fixed_prior_lineage[-1]["until"]:
                    kernel=self._mist_kernel_snapshot(prior);kernel.update(until=until,
                        provenance="retained_supported_input_kernel",source_identity=self._mist_fit_identity(prior)[:9])
                    fixed_prior_lineage.append(kernel)
            if fixed_prior_lineage:
                after=fixed_prior_lineage[-1]["until"]
                fixed_prior_intervals=[(a,min(b,after),p) for a,b,p in intervals if min(b,after)>a]
                if fixed_prior_intervals:
                    old_curve=self._mist_response_curve(times,fixed_prior_intervals,prior)
                    y=[value-old for value,old in zip(y,old_curve)]
                    fixed_prior_identity=self._mist_fit_identity(prior)
                intervals=[(max(a,after),b,p) for a,b,p in intervals if b>after]
                if not intervals:return None

        powered = sum(max(0., min(b, times[train-1])-max(a, times[0]))*p for a, b, p in intervals)
        # Constant ON is inseparable from passive load. Temperature features
        # cannot create the absent OFF/ON contrast or justify a causal gain.
        if direction<0 and (powered <= 0. or powered < minimum_power or span-powered < 5.):
            return None
        families = [("quadratic", [[1., t, t*t] for t in x], (0., 1/span, 2*x[-1]/span))]
        for tau in (60., 100., 200., 500., 1000., 2000.):
            families.append((f"relaxation_{tau:g}",
                [[1., math.exp(-(stamp-times[0])/tau)] for stamp in times],
                (0., -math.exp(-(times[-1]-times[0])/tau)/tau)))
        passive = None
        hypothesis_families=[]
        for label, basis, derivatives in families:
            family_info=dict(base=label,origin=times[0],span=span,transforms=[])
            for feature_label, feature, minimum_scale in thermal_features:
                mean = sum(feature[:train])/train
                feature_scale = math.sqrt(sum((v-mean)**2 for v in feature[:train])/train)
                if feature_scale < minimum_scale:
                    continue
                size = len(basis[0])
                matrix = [[sum(row[i]*row[j] for row in basis[:train]) for j in range(size)] for i in range(size)]
                projection = self._solve(matrix, [sum(row[i]*v for row, v in zip(basis[:train], feature[:train]))
                                                  for i in range(size)])
                if projection is None:
                    continue
                residual = [v-sum(a*b for a, b in zip(row, projection)) for row, v in zip(basis, feature)]
                scale = math.sqrt(sum(v*v for v in residual[:train])/train)
                if scale < max(1e-8, feature_scale*.001):
                    continue
                # q=(f(T)-B*projection)/scale. With T frozen, f'(T)=0;
                # recursively preserve the derivative of the removed basis.
                frozen_derivative = -sum(a*b for a, b in zip(derivatives, projection))/scale
                family_info['transforms'].append((tuple(projection),scale))
                basis = [row+[v/scale] for row, v in zip(basis, residual)]
                derivatives = tuple(derivatives)+(frozen_derivative,)
                label += "+"+feature_label
            size = len(basis[0])
            if train <= size+8:
                continue
            matrix = [[sum(row[i]*row[j] for row in basis[:train]) for j in range(size)] for i in range(size)]
            coefficients = self._solve(matrix, [sum(row[i]*v for row, v in zip(basis[:train], y[:train]))
                                                for i in range(size)])
            if coefficients is None:
                continue
            hypothesis_families.append((label,basis,derivatives,matrix,family_info))
            residual = [v-sum(a*b for a, b in zip(row, coefficients)) for row, v in zip(basis, y)]
            mse = sum(v*v for v in residual[:train])/train
            score = mse*train/(train-size)
            if passive is None or score < passive[0]:
                passive = score, mse, label, basis, derivatives, matrix, coefficients, residual
        if passive is None:
            return None
        if _bridge is not None:
            archive=self._mist_bridge_fit(_bridge)
            if archive is None:return None
            result=self._fixed_mist_execution_candidate(archive,times,feedback_y,train,
                hypothesis_families,intervals,generation,bridge=_bridge)
            if result is not None:result['observed_temperature_range']=[min(measured_temperatures),max(measured_temperatures)]
            return result
        _, baseline_mse, label, basis, derivatives, matrix, baseline, residual_y = passive
        size, best = len(basis[0]), None
        previous=self.fits.get(1) if direction>0 else None
        if previous is not None and generation==self.generation:
            self.last_fixed_mist_execution_candidate=self._fixed_mist_execution_candidate(
                previous,times,feedback_y,train,hypothesis_families,actual_intervals_for_verification,generation)
        if previous is not None and self.mist_prediction_confident(previous) and generation==self.generation:
            after=previous.get("fitted_at",times[-1]);end=times[train-1]-previous["delay_s"]-2.*previous["tau_s"]
            mature=[(max(a,after),min(b,end),p) for a,b,p in intervals if min(b,end)>max(a,after)
                    and times[0]<=max(a,after)+previous["delay_s"]]
            new=[(max(a,after),b,p) for a,b,p in intervals if b>after]
            noise=max(previous.get("rmse",0.),previous.get("validation_rmse",0.),math.sqrt(baseline_mse))
            if mature and previous["gain"]*sum((b-a)*p for a,b,p in mature)>=max(.2,6.*noise):
                curve=self._dose_curve(times,new,previous["delay_s"],previous["tau_s"])
                past=fixed_prior_intervals
                adjusted=y
                # Each hypothesis selects its own nuisance on TRAIN only.
                # A null-optimal relaxation cannot constrain the fixed-input
                # hypothesis to a different physical net-load family.
                fixed_choice=None
                fixed_values=[v-previous['gain']*x for v,x in zip(adjusted,curve)]
                for family_label,family_basis,family_derivatives,family_matrix,family_info in hypothesis_families:
                    family_size=len(family_basis[0])
                    beta=self._solve(family_matrix,[sum(row[i]*v for row,v in zip(family_basis[:train],fixed_values[:train])) for i in range(family_size)])
                    if beta is None or abs(sum(a*b for a,b in zip(beta,family_derivatives)))>.25:continue
                    error=[v-sum(a*b for a,b in zip(row,beta)) for row,v in zip(family_basis,fixed_values)]
                    score=sum(v*v for v in error[:train])/max(1,train-family_size)
                    if fixed_choice is None or score<fixed_choice[0]:
                        fixed_choice=(score,family_label,family_basis,family_matrix)
                cbasis=fixed_choice[2] if fixed_choice else basis
                cmatrix=fixed_choice[3] if fixed_choice else matrix
                csize=len(cbasis[0])
                passive_coeff=self._solve(cmatrix,[sum(row[i]*v for row,v in zip(cbasis[:train],adjusted[:train])) for i in range(csize)])
                challenged_y=([v-sum(a*b for a,b in zip(row,passive_coeff)) for row,v in zip(cbasis,adjusted)]
                              if passive_coeff is not None else None)
                projection=(self._solve(cmatrix,[sum(row[i]*v for row,v in zip(cbasis[:train],curve[:train])) for i in range(csize)]) if fixed_choice else None)
                if projection is not None and challenged_y is not None:
                    e=[v-sum(a*b for a,b in zip(row,projection)) for row,v in zip(cbasis,curve)]
                    ee=sum(v*v for v in e[:train]);mean=sum(curve[:train])/train
                    ratio=ee/max(1e-12,sum((v-mean)**2 for v in curve[:train]))
                    if ee>=.01 and ratio>=.02:
                        coefficient=sum(a*b for a,b in zip(e[:train],challenged_y[:train]))/ee
                        errors_free=[y-coefficient*x for y,x in zip(challenged_y,e)]
                        stderr=math.sqrt(sum(v*v for v in errors_free[:train])/max(1,train-csize-1)/ee)
                        fixed=[y-previous["gain"]*x for y,x in zip(challenged_y,e)]
                        hold=sum(v*v for v in fixed[train:])/(n-train)
                        null=sum(v*v for v in residual_y[train:])/(n-train)
                        # Normal first-MV timing uncertainty is not delivered
                        # energy. Propagate its bounded response through the
                        # SAME frozen TRAIN nuisance operator before declaring
                        # a kernel contradiction from observed-MV timestamps.
                        onset=[(r['first_positive_at']-r['seconds_upper'],r['first_positive_at'],r.get('fraction',1.))
                               for r in getattr(self,'mist_normal_onset_uncertainty',[])
                               if r['seconds_upper']>0. and r['first_positive_at']>after]
                        uncertainty=0.;coefficient_uncertainty=0.;hold_lower=hold;null_upper=null
                        maximum_lower=max(abs(v) for v in fixed[train:])
                        if onset:
                            inverse_columns=[];null_inverse_columns=[]
                            for column in range(csize):
                                unit=[1. if j==column else 0. for j in range(csize)]
                                inverse_columns.append(self._solve(cmatrix,unit))
                            for column in range(size):
                                unit=[1. if j==column else 0. for j in range(size)]
                                null_inverse_columns.append(self._solve(matrix,unit))
                            if any(row is None for row in inverse_columns+null_inverse_columns):
                                coefficient_uncertainty=float('inf');hold_lower=0.;maximum_lower=0.
                            else:
                                bounds=[];null_bounds=[]
                                for family_basis,columns,dimension,destination in (
                                        (cbasis,inverse_columns,csize,bounds),(basis,null_inverse_columns,size,null_bounds)):
                                    for index,row in enumerate(family_basis[train:]):
                                        weights=[sum(row[j]*columns[j][k] for j in range(dimension)) for k in range(dimension)]
                                        functional=[-sum(a*b for a,b in zip(weights,feature)) for feature in family_basis[:train]]+[0.]*(n-train)
                                        functional[train+index]=1.
                                        destination.append(self._mist_onset_functional_bounds(times,functional,onset,previous))
                                uncertainty=max((max(abs(a),abs(b)) for a,b in bounds),default=0.)
                                coefficient_bounds=self._mist_onset_functional_bounds(times[:train],[v/ee for v in e[:train]],onset,previous)
                                coefficient_uncertainty=max(0.,-coefficient_bounds[0])
                                lower=[max(0.,lo-v,v-hi) for v,(lo,hi) in zip(fixed[train:],bounds)]
                                hold_lower=sum(v*v for v in lower)/(n-train)
                                null_upper=sum(max(abs(v-lo),abs(v-hi))**2 for v,(lo,hi) in zip(residual_y[train:],null_bounds))/(n-train)
                                maximum_lower=max(lower,default=0.)
                        self.last_mist_null_observability=dict(at=times[-1],available=hold_lower>.25**2,
                            input_timing_residual_bound=uncertainty,normal_onset_intervals=onset,
                            fixed_TRAIN_family=fixed_choice[1],null_TRAIN_family=label)
                        if (coefficient+coefficient_uncertainty+3.*math.hypot(stderr,previous.get("gain_standard_error",0.))<previous["gain"]
                                and hold_lower>.25**2 and hold_lower>null_upper/.9 and maximum_lower>.5):
                            self.last_mist_kernel_rejection=dict(at=times[-1],generation=generation,
                                fit_identity=self._mist_fit_identity(previous),new_training_intervals=mature,
                                residual_ee=ee,contrast_ratio=ratio,TRAIN_response_coefficient=coefficient,
                                TRAIN_standard_error=stderr,fixed_heldout_rmse=math.sqrt(hold),
                                null_heldout_rmse=math.sqrt(null),fixed_old_input_intervals=past,
                                TRAIN_input_observability_coefficient_bound=coefficient_uncertainty,
                                fixed_heldout_lower_rmse=math.sqrt(hold_lower),null_heldout_upper_rmse=math.sqrt(null_upper),
                                old_tail_basis="prior_kernel_fixed_common_to_both_hypotheses",
                                kind="fixed_kernel_vs_frozen_TRAIN_null_challenge",
                                fixed_TRAIN_family=fixed_choice[1],null_TRAIN_family=label)
        for delay in tuple(range(0, 27, 2))+(30, 36, 42, 48, 54, 60, 72, 90):
            for tau in (2., 4., 6., 8., 12., 16., 24., 32., 48., 64., 96., 128.):
                effect = [direction*v for v in self._dose_curve(times, intervals, delay, tau)]
                nuisance = self._solve(matrix, [sum(row[i]*v for row, v in zip(basis[:train], effect[:train]))
                                                for i in range(size)])
                if nuisance is None:
                    continue
                residual_e = [v-sum(a*b for a, b in zip(row, nuisance)) for row, v in zip(basis, effect)]
                ee = sum(v*v for v in residual_e[:train])
                e_mean = sum(effect[:train])/train
                centered_energy = sum((v-e_mean)**2 for v in effect[:train])
                energy_ratio = ee/max(1e-12, centered_energy)
                if ee < .01 or energy_ratio < .02:
                    continue
                aligned_power=powered
                if direction>0:
                    aligned_power=sum(max(0.,min(b+delay,times[train-1])-max(a+delay,times[0]))*p
                                      for a,b,p in intervals)
                    # Known real input may precede the PV window when its
                    # delayed leading edge and settled tail are observed IN
                    # TRAIN. Pre-window response/heldout-only input is not proof.
                    if (aligned_power<=0. or span-aligned_power<5. or not any(
                            times[0]<=a+delay and b+delay+2*tau<=times[train-1]
                            for a,b,p in intervals)):
                        continue
                    epoch=getattr(self,"mist_acquisition_epoch",None)
                    previous=self.fits.get(1)
                    replacement_after=(previous.get("fitted_at") if pilot.get("prediction_only_observation") and previous else None)
                    if epoch is not None or replacement_after is not None:
                        proof_after=(epoch["closed_at"] if epoch.get("closed") else epoch["opened_at"]) if epoch is not None else replacement_after
                        if replacement_after is not None:proof_after=max(proof_after,replacement_after)
                        fresh=[(max(a,proof_after),b,p) for a,b,p in intervals if b>proof_after]
                        fresh_power=sum((b-a)*p for a,b,p in fresh
                            if times[0]<=a+delay and b+delay+2*tau<=times[train-1])
                        if fresh_power<=0.:continue
                gain = sum(a*b for a, b in zip(residual_e[:train], residual_y[:train]))/ee
                if not .002 <= gain <= 8.:
                    continue
                coefficients = [a-gain*b for a, b in zip(baseline, nuisance)]
                drift = sum(a*b for a, b in zip(coefficients, derivatives))
                if not math.isfinite(drift) or abs(drift) > .25:
                    continue
                errors = [v-gain*e for v, e in zip(residual_y, residual_e)]
                mse = sum(v*v for v in errors[:train])/train
                stderr = math.sqrt(sum(v*v for v in errors[:train])/max(1, train-size-1)/ee)
                score = mse+1e-8*tau+1e-9*delay
                if best is None or score < best[0]:
                    best = score, dict(gain=gain, gain_standard_error=stderr, delay_s=float(delay), tau_s=tau,
                        drift_per_s=drift, samples=n, training_samples=train, pulse_s=length,
                        aligned_training_input_s=aligned_power if direction>0 else None,rmse=math.sqrt(mse),
                        baseline_rmse=math.sqrt(baseline_mse), passive_model=label,
                        variance_reduction=1-mse/max(1e-12, baseline_mse), dose_residual_energy_ratio=energy_ratio,
                        training_end=times[train-1], fitted_at=times[-1]), errors
        if best is None:
            if direction>0:self.last_mist_fit_gate=dict(at=times[-1],failed=['no_candidate'],gain=None,standard_error=None,rmse=None)
            return None
        _, fit, errors = best
        if direction<0:fit.pop("aligned_training_input_s",None)
        self.last_fit_candidate = dict(fit)
        # No selection or refitting after this point: held-out Y only rejects.
        hold_mse = sum(v*v for v in errors[train:])/(n-train)
        passive_hold_mse = sum(v*v for v in residual_y[train:])/(n-train)
        fit.update(validation_samples=n-train, validation_span_s=times[-1]-times[train],
                   validation_rmse=math.sqrt(hold_mse), validation_baseline_rmse=math.sqrt(passive_hold_mse),
                   validation_kind="chronological_heldout", operating_pv_range=[min(feedback_y), max(feedback_y)],
                   operating_pv_at_fit=feedback_y[-1],temperature_reference=measured_temperatures[-1],
                   temperature_range=[min(measured_temperatures),max(measured_temperatures)],
                   temperature_scope_c=2.)
        mature = any((times[0]<=a+fit["delay_s"] if direction>0 else times[0]<=b)
                     and b+fit["delay_s"]+2*fit["tau_s"]<=times[train-1] for a,b,p in intervals)
        self.last_fit_candidate.update(fit)  # Diagnostics only; selection remains TRAIN-only.
        if direction>0:self._note_mist_fit_gate(times[-1],fit,dict(mature=mature,rmse=fit["rmse"]<=.25,
            variance=fit["rmse"]**2<=.65*baseline_mse,heldout=hold_mse<=.25**2,null=hold_mse<=.9*passive_hold_mse,
            gain_se=fit["gain"]>=3*fit["gain_standard_error"],
            signal=fit["gain"]*min(fit["aligned_training_input_s"],5.)>=max(.1,3*fit["rmse"]),
            kernel=fit["delay_s"]<90 and fit["tau_s"]<128))
        if not (mature and fit["rmse"] <= .25 and fit["rmse"]**2 <= .65*baseline_mse
                and hold_mse <= .25**2 and hold_mse <= .9*passive_hold_mse
                and fit["gain"] >= 3*fit["gain_standard_error"]
                and fit["gain"]*min(fit["aligned_training_input_s"] if direction>0 else length, 5.) >= max(.1, 3*fit["rmse"])
                and fit["delay_s"] < 90 and fit["tau_s"] < 128):
            return None
        fit["passive_drift_confirmed"] = self.quiet_environment(times[-1])
        if not fit["passive_drift_confirmed"]:
            fit["drift_per_s"] = 0.
        fit["identified_drift_per_s"]=fit["drift_per_s"]
        if fixed_prior_lineage:
            fit["fixed_prior_kernel_lineage"]=fixed_prior_lineage
        if fixed_prior_identity is not None:
            fit["fixed_prior_kernel_identity"]=fixed_prior_identity
            fit["fixed_prior_actual_intervals"]=fixed_prior_intervals
        if direction>0:
            previous=self.fits.get(1)
            if previous is not None and not previous.get("reference_transfer"):
                after=previous.get("fitted_at",times[-1])
                fresh=[(max(a,after),b,p) for a,b,p in intervals if b>after
                    and times[0]<=max(a,after)+fit["delay_s"]
                    and b+fit["delay_s"]+2.*fit["tau_s"]<=times[train-1]]
                curve=self._dose_curve(times,fresh,fit["delay_s"],fit["tau_s"]) if fresh else []
                signal=max(.1,3.*max(fit["rmse"],fit["validation_rmse"],previous.get("rmse",0.),previous.get("validation_rmse",0.)))
                if curve and fit["gain"]*sum((b-a)*p for a,b,p in fresh)>=signal:
                    nuisance=self._solve(matrix,[sum(row[i]*v for row,v in zip(basis[:train],curve[:train])) for i in range(size)])
                    if nuisance is not None:
                        innovation=[v-sum(a*b for a,b in zip(row,nuisance)) for row,v in zip(basis,curve)]
                        ee=sum(v*v for v in innovation[:train]);mean=sum(curve[:train])/train
                        ratio=ee/max(1e-12,sum((v-mean)**2 for v in curve[:train]))
                        stderr=math.sqrt(sum(v*v for v in errors[:train])/max(1,train-size-1)/max(1e-12,ee))
                        if ee>=.01 and ratio>=.02 and fit["gain"]>=3.*stderr:
                            old=self._dose_curve(times,fresh,previous["delay_s"],previous["tau_s"])
                            limits=[2.*previous.get("gain_standard_error",0.)*a+2.*fit.get("gain_standard_error",0.)*b+signal for a,b in zip(old,curve)]
                            differences=[abs(previous["gain"]*a-fit["gain"]*b) for a,b in zip(old,curve)]
                            consistent=all(a<=b for a,b in zip(differences,limits))
                            fit["mist_kernel_confirmation_candidate"]=dict(previous_identity=self._mist_fit_identity(previous),
                                new_identity=self._mist_fit_identity(fit),postfit_after=after,training_end=times[train-1],
                                actual_intervals=fresh,signal_rh=signal,residual_ee=ee,contrast_ratio=ratio,
                                gain_standard_error=stderr,consistent=consistent,
                                worst_kernel_disagreement=max(differences),comparison_bound=max(limits))
        if direction>0:
            epoch=getattr(self,"mist_acquisition_epoch",None)
            previous=self.fits.get(1)
            replacement_after=(previous.get("fitted_at") if pilot.get("prediction_only_observation") and previous else None)
            if epoch is not None or replacement_after is not None:
                proof_after=(epoch["closed_at"] if epoch.get("closed") else epoch["opened_at"]) if epoch is not None else replacement_after
                if replacement_after is not None:proof_after=max(proof_after,replacement_after)
                fresh_power=sum((b-max(a,proof_after))*p for a,b,p in intervals
                    if b>proof_after and times[0]<=max(a,proof_after)+fit["delay_s"]
                    and b+fit["delay_s"]+2*fit["tau_s"]<=times[train-1])
                self.last_fit_candidate.update(fresh_training_input_s=fresh_power,
                    fresh_signal_rh=fit["gain"]*fresh_power,fresh_signal_required=max(.2,6*fit["rmse"]))
                if fit["gain"]*fresh_power<max(.2,6*fit["rmse"]):
                    self.last_mist_fit_gate['failed'].append('fresh_signal');return None
                fit["acquisition_proof_after"]=proof_after
                fit["acquisition_training_input_s"]=fresh_power
            train_inputs=[(a,b,p) for a,b,p in intervals
                          if b+fit["delay_s"]>times[0] and a+fit["delay_s"]<times[train-1]]
            physical_episodes=self._mist_positive_episodes()
            train_episodes=sum(any(a<end and b>start for a,b,p in train_inputs)
                               for start,end in physical_episodes)
            single_short=train_episodes<2 and fit["aligned_training_input_s"]<4.
            if single_short:
                if not self.history or fit["gain"]*fit["aligned_training_input_s"]<max(.2,6*fit["rmse"]):
                    self.last_mist_fit_gate['failed'].append('single_short_signal');return None
                first_input=train_inputs[0][0]
                raw_points={origin+t:v for t,v in pilot["samples"] if origin+t<=times[train-1]}
                raw_points.update({t:v for t,v in pilot.get("off_baseline_samples",[])})
                if pilot.get("generation",self.generation)==self.generation:
                    allowed_stamps={t for t,ok in pilot.get("allowed_history",[]) if ok}
                    raw_points.update({t:v for t,v in self.motion_samples
                        if times[0]<=t<=times[train-1] and t in allowed_stamps})
                off=sorted((t,v) for t,v in raw_points.items() if first_input-45.<=t<=first_input)
                if len(off)<12 or off[-1][0]-off[0][0]<10.:return None
                if any(p>0 and a<first_input and b>off[0][0]-90.
                       for a,b,d,p,g in self.history):return None
                mt=sum(t for t,v in off)/len(off);mv=sum(v for t,v in off)/len(off)
                slope=sum((t-mt)*(v-mv) for t,v in off)/sum((t-mt)**2 for t,v in off)
                off_rmse=math.sqrt(sum((v-mv-slope*(t-mt))**2 for t,v in off)/len(off))
                end=train_inputs[0][1]+fit["delay_s"]+2*fit["tau_s"]
                response=[v-mv-slope*(t-mt) for t,v in sorted(raw_points.items())
                          if times[0]<=t<=times[train-1] and end-8.<=t<=end+8.]
                if len(response)<5 or sum(response)/len(response)<max(.2,6*math.hypot(fit["rmse"],off_rmse)):
                    self.last_mist_fit_gate['failed'].append('single_short_response');return None
            records=[]
            for record in getattr(self,"mist_request_records",[]):
                if record[4]!=generation:continue
                actual=[(max(a,record[0]),min(b,record[1])) for a,b,p in intervals
                        if b>record[0] and a<record[1]]
                if (actual and times[0]<=min(a for a,b in actual)+fit["delay_s"]
                        and max(b for a,b in actual)+fit["delay_s"]+2*fit["tau_s"]<=times[train-1]):
                    records.append(record)
            # All actual input stays in the fit above. A smaller request sharing a window
            # with larger water cannot take a proof role from that water's response.
            floor=self._mist_larger_far_floor(times[0],times[-1],fit["delay_s"],fit["tau_s"])
            if floor is not None:records=[r for r in records if r[2]>=floor]
            mature_inputs=[(a,b,p) for a,b,p in train_inputs if times[0]<=a+fit["delay_s"]
                           and b+fit["delay_s"]+2*fit["tau_s"]<=times[train-1]]
            if getattr(self,"mist_shape_unconfirmed",False):
                mature_episodes=sum(any(a<end and b>start for a,b,p in mature_inputs)
                                    for start,end in physical_episodes)
                if not records or mature_episodes<2 and not single_short:
                    self.last_mist_fit_gate['failed'].append('waveform_episodes');return None
            if records:
                duration=min(r[2] for r in records)
                fit["qualified_min_request_s"]=duration
                fit["training_start"]=times[0]
                fit["mist_waveform_proof"]=dict(kind="actual_train_mature_requests",
                    fit_identity=self._mist_fit_identity(fit),generation=generation,
                    training_start=times[0],training_end=times[train-1],
                    temperature_reference=fit["temperature_reference"],minimum_request_s=duration,
                    requests=[dict(enabled_at=r[0],off_at=r[1],requested_s=r[2],
                        actual_positive_s=r[3],actual_intervals=[(max(a,r[0]),min(b,r[1]),p)
                            for a,b,p in intervals if b>r[0] and a<r[1]]) for r in records])
            if records and generation==self.generation:
                novel=[(a,b,p) for a,b,p in intervals if a>times[train-1] and times[train]<=a+fit["delay_s"]
                    and b+fit["delay_s"]+2.*fit["tau_s"]<=times[-1]
                    and any(start>times[train-1] and start<=a<b<=end for start,end in physical_episodes)]
                novel_records=[r for r in getattr(self,"mist_request_records",[]) if r[4]==generation
                    and r[0]>times[train-1] and r[1]+fit["delay_s"]+2.*fit["tau_s"]<=times[-1]
                    and any(a>=r[0] and b<=r[1] for a,b,p in novel)]
                if floor is not None:novel_records=[r for r in novel_records if r[2]>=floor]
                if novel and novel_records:
                    curve=self._dose_curve(times,novel,fit["delay_s"],fit["tau_s"])
                    raw_ee=sum(v*v for v in curve[train:])
                    # New input must be distinguishable from the SAME nuisance
                    # family, with its coefficient uncertainty constrained by
                    # TRAIN. Feature-only projection never fits heldout Y.
                    combined=[[matrix[i][j]+sum(row[i]*row[j] for row in basis[train:])
                               for j in range(size)] for i in range(size)]
                    cross=[sum(row[i]*v for row,v in zip(basis[train:],curve[train:])) for i in range(size)]
                    projection=self._solve(combined,cross)
                    ee=max(0.,raw_ee-sum(a*b for a,b in zip(cross,projection))) if projection is not None else 0.
                    stderr=max(fit["gain_standard_error"],math.sqrt(max(hold_mse,fit["rmse"]**2)/max(1e-12,ee)))
                    self.last_fit_candidate.update(novel_heldout_input_s=sum((b-a)*p for a,b,p in novel),
                        novel_heldout_raw_ee=raw_ee,novel_heldout_ee=ee,novel_heldout_gain_standard_error=stderr)
                    mean=sum(curve[train:])/(n-train)
                    contrast=ee/max(1e-12,sum((v-mean)**2 for v in curve[train:]))
                    self.last_fit_candidate["novel_heldout_contrast_ratio"]=contrast
                    if ee>=.01 and contrast>=.02:
                        fit["mist_heldout_waveform_proof"]=dict(kind="accepted_novel_heldout_requests",
                            fit_identity=self._mist_fit_identity(fit),generation=generation,training_end=times[train-1],
                            validated_at=times[-1],requests=novel_records,actual_intervals=novel)
                        fit["mist_prediction_proof"]=dict(kind="chronological_novel_heldout_response",available=True,
                            fit_identity=self._mist_fit_identity(fit),generation=generation,validated_at=times[-1],
                            max_input_s=max([self.mist_training_input_limit(fit)]+[r[3] for r in novel_records]),
                            training_end=times[train-1],novel_actual_intervals=novel,
                            novel_request_ids=[(r[0],r[1],r[4]) for r in novel_records],novel_heldout_ee=ee,
                            gain_standard_error=stderr,independently_gain_identified=False,
                            evidence_kind="conditional_fixed_TRAIN_prediction_validation",
                            novel_signal_rh=fit["gain"]*sum((b-a)*p for a,b,p in novel))
            ids={(r[0],r[1],r[4]) for r in records}
            ids.update((r[0],r[1],r[4]) for r in fit.get("mist_heldout_waveform_proof",{}).get("requests",[]))
            executions=[dict(r) for r in getattr(self,"mist_request_execution_records",[])
                if (r["enabled_at"],r["off_at"],r["generation"]) in ids and r.get("complete")]
            if executions:
                fit["mist_execution_proof"]=dict(kind="conditional_request_timing_domain",
                    fit_identity=self._mist_fit_identity(fit),generation=generation,validated_at=times[-1],
                    requests=executions,independently_gain_identified=False)
        return fit

    def _fit_thermal(self, pilot):
        samples = pilot["samples"]
        length = pilot["reported_power_s"]
        if len(samples) < 20 or length < 1.5 or pilot["power_samples"] < 2:
            return None
        # One weak dose cannot establish a moisture response. Short doses may
        # instead accumulate evidence across independent, separated corrections.
        if self.kind == "humidity" and pilot["direction"] > 0 and length < 4.:
            starts = [start for start, end, direction, power, generation in self.history
                      if direction == 1 and power > 0 and generation == pilot.get("generation", self.generation)]
            if len(starts) < 2:
                return None
        origin = pilot.get("start", 0.)
        cutoff = max(samples[-1][0] - 300., pilot.get("fit_start", origin) - origin)
        samples = [(t, v) for t, v in samples if t >= cutoff]
        if len(samples) < 20 or samples[-1][0] - samples[0][0] < 40:
            return None
        if len(samples) > 161:
            samples = [samples[round(i * (len(samples) - 1) / 160)] for i in range(161)]
        absolute_times = [t + origin for t, _ in samples]
        span = samples[-1][0] - samples[0][0]
        t = [(x[0] - samples[0][0]) / span for x in samples]
        y, n = [x[1] for x in samples], len(samples)
        train=sum(stamp<=absolute_times[0]+.8*(absolute_times[-1]-absolute_times[0]) for stamp in absolute_times)
        if train<20 or n-train<5 or absolute_times[-1]-absolute_times[train]<8.:return None
        # An inactive chamber relaxes exponentially. A quadratic alone can
        # mistake that passive curvature for a weak actuator's delayed response.
        # Demand improvement over the best bounded passive model, not merely a
        # straight line. Quadratic remains useful during slow local disturbances.
        families = [("quadratic", [[1., x, x * x] for x in t], (0., 1 / span, 2 / span))]
        for drift_tau in (60., 100., 200., 500., 1000., 2000.):
            families.append((f"relaxation_{drift_tau:g}", [[1., math.exp(-x * span / drift_tau)] for x in t],
                             (0., -math.exp(-span / drift_tau) / drift_tau)))
        passive = None
        for label, columns, derivatives in families:
            # Small temperature cycles become measured nuisance information,
            # rather than a reason to suspend moisture learning. Orthogonal
            # features avoid singular fits when temperature is nearly constant.
            if self.kind == "humidity" and self.environment_samples:
                environment = self.environment_samples
                for lag in (0., 10., 20.):
                    feature, index = [], 0
                    for stamp in absolute_times:
                        while index + 1 < len(environment) and environment[index + 1][0] <= stamp - lag:
                            index += 1
                        if not 0 <= stamp - lag - environment[index][0] <= 3.:
                            feature = []
                            break
                        feature.append(environment[index][1])
                    if not feature:
                        continue
                    count = len(columns[0])
                    gram = [[sum(row[i]*row[j] for row in columns) for j in range(count)] for i in range(count)]
                    projection = self._solve(gram, [sum(row[i]*v for row,v in zip(columns,feature)) for i in range(count)])
                    if projection is None:
                        continue
                    residual = [v-sum(a*b for a,b in zip(row,projection)) for row,v in zip(columns,feature)]
                    scale = math.sqrt(sum(v*v for v in residual)/n)
                    if scale < .01:
                        continue
                    normalized = [v/scale for v in residual]
                    columns = [row+[v] for row,v in zip(columns,normalized)]
                    derivatives = tuple(derivatives) + ((normalized[-1]-normalized[-2])/(absolute_times[-1]-absolute_times[-2]),)
                    label += f"+temperature_{lag:g}s"
            size = len(columns[0])
            gram = [[sum(row[i] * row[j] for row in columns[:train]) for j in range(size)] for i in range(size)]
            coefficients = self._solve(gram, [sum(row[i] * v for row, v in zip(columns[:train], y[:train])) for i in range(size)])
            if coefficients is None:
                continue
            residual = [v - sum(a * b for a, b in zip(row, coefficients)) for row, v in zip(columns, y)]
            mse = sum(v * v for v in residual[:train]) / train
            if passive is None or mse < passive[0]:
                passive = mse, label, columns, derivatives, gram, coefficients, residual
        if passive is None:
            return None
        baseline_mse, passive_label, basis, derivatives, matrix, baseline, residual_y = passive
        size = len(basis[0])
        direction, generation = pilot["direction"], pilot.get("generation", self.generation)
        intervals = [(start, end, fraction) for start, end, d, fraction, g in self.history
                     if d == direction and g == generation and fraction > 0]
        if not intervals:
            # Public analytical fixtures can omit transport history.
            intervals = [(origin, origin + length, 1.)]
        powered=sum(max(0.,min(b,absolute_times[train-1])-max(a,absolute_times[0]))*p for a,b,p in intervals)
        if powered<1.5 or absolute_times[train-1]-absolute_times[0]-powered<5.:return None
        best = None
        delays = tuple(range(0, 27, 2)) + (30, 36, 42, 48, 54, 60, 72, 90)
        for delay in delays:
            for tau in (2., 4., 6., 8., 12., 16., 24., 32., 48., 64., 96., 128.):
                e = [direction * v for v in self._dose_curve(absolute_times, intervals, delay, tau)]
                nuisance = self._solve(matrix, [sum(row[i] * v for row, v in zip(basis[:train], e[:train])) for i in range(size)])
                if nuisance is None:
                    continue
                residual_e = [v - sum(a * b for a, b in zip(row, nuisance)) for row, v in zip(basis, e)]
                ee = sum(v * v for v in residual_e[:train])
                mean_effect=sum(e[:train])/train
                independent_energy=ee/max(1e-12,sum((v-mean_effect)**2 for v in e[:train]))
                if ee <= .01 or independent_energy<.02:
                    continue
                gain = sum(a * b for a, b in zip(residual_e[:train], residual_y[:train])) / ee
                coefficients = [a - gain * b for a, b in zip(baseline, nuisance)]
                drift = sum(a * b for a, b in zip(coefficients, derivatives))
                maximum_gain = 8. if self.kind == "humidity" else 2.
                if not .002 <= gain <= maximum_gain or abs(drift) > .25:
                    continue
                errors=[v-gain*effect for v,effect in zip(residual_y,residual_e)]
                mse = sum(v*v for v in errors[:train]) / train
                stderr = math.sqrt(mse / max(1e-8, ee))
                # Only a very small complexity preference: a large tau penalty
                # would falsely force a slow tail into a short-response model.
                score = mse + 1e-8 * tau + 1e-9 * delay
                if best is None or score < best[0]:
                    best = (score, dict(gain=gain, gain_standard_error=stderr,
                                      delay_s=float(delay), tau_s=tau, drift_per_s=drift,
                                      samples=n, pulse_s=length, rmse=math.sqrt(mse),
                                      baseline_rmse=math.sqrt(baseline_mse),
                                      passive_model=passive_label,
                                      variance_reduction=1 - mse / max(1e-12, baseline_mse),
                                      fitted_at=absolute_times[-1],training_end=absolute_times[train-1],
                                      dose_residual_energy_ratio=independent_energy),errors)
        if best is None:
            return None
        fit = best[1]
        errors=best[2]
        hold_mse=sum(v*v for v in errors[train:])/(n-train)
        passive_hold_mse=sum(v*v for v in residual_y[train:])/(n-train)
        fit.update(validation_kind="chronological_heldout",validation_rmse=math.sqrt(hold_mse),
                   validation_baseline_rmse=math.sqrt(passive_hold_mse),validation_samples=n-train,
                   prediction_validated=True,gain_identified=False)
        fit["prediction_error_bound"]=(min(.5,2.*math.sqrt(hold_mse))
                                       if self.kind=="temperature" and direction>0 else 0.)
        self.last_fit_candidate=dict(fit)
        fit["operating_pv_range"] = [min(y),max(y)]
        fit["operating_pv_at_fit"] = y[-1]
        mature=any(absolute_times[0]<=end and end+fit["delay_s"]+2*fit["tau_s"]<=absolute_times[train-1]
                   for _,end,_ in intervals)
        noise_limit = .25 if self.kind == "humidity" else .1
        validation_limit=.25 if self.kind=="temperature" and direction>0 else noise_limit
        return (fit if mature and fit["rmse"] <= noise_limit and fit["rmse"] ** 2 <= .65 * baseline_mse
                and hold_mse<=validation_limit**2 and hold_mse<=.9*passive_hold_mse
                and fit["gain"] >= 3 * fit["gain_standard_error"]
                and fit["gain"] * min(length, 5.) >= max(.1, 3 * fit["rmse"])
                and fit["delay_s"] < 90 and fit["tau_s"] < 128 else None)

    def _account_output(self, now, active_direction, output):
        """Integrate observed power, including acknowledged edges between polls."""
        fraction = max(0., min(1., output / 100.)) if active_direction else 0.
        if (self.pilot is not None and active_direction == self.pilot["direction"]
                and fraction > 0 and not self.pilot.get("pulse_has_power",False)):
            self.pilot["pulse_has_power"] = True
            self.pilot["powered_pulse_count"] = self.pilot.get("powered_pulse_count",0)+1
        if self.last_observation is not None:
            last_t, last_direction, last_fraction, last_generation = self.last_observation
            dt = now - last_t
            if 0 < dt <= 10:
                if (self.history and self.history[-1][1] == last_t
                        and self.history[-1][2:] == (last_direction, last_fraction, last_generation)):
                    self.history[-1] = (self.history[-1][0], now, last_direction, last_fraction, last_generation)
                else:
                    self.history.append((last_t, now, last_direction, last_fraction, last_generation))
                if self.pilot is not None and last_direction == self.pilot["direction"]:
                    self.pilot["reported_power_s"] += dt * last_fraction
                    if (self.kind=="humidity" and last_direction>0 and last_fraction>0.
                            and self.pilot.get("power_samples",0)==0):
                        # A late OFF-created observer still has this genuinely
                        # observed positive interval, even between PV samples.
                        self.pilot["power_samples"]=1
                verification=getattr(self,"mist_verification",None)
                if verification is not None and not verification.get("closed") and last_direction>0:
                    verification["powered_s"]+=max(0.,now-max(last_t,verification["opened_at"]))*last_fraction
                epoch=getattr(self,"mist_acquisition_epoch",None)
                if epoch is not None and not epoch.get("closed") and last_direction>0:
                    epoch["powered_s"]+=max(0.,now-max(last_t,epoch["opened_at"]))*last_fraction
            elif dt > 10:
                self.pilot = None
                # A missing observation does not undo a confirmed earlier dose.
                # Do not integrate the gap; preserve known intervals and tails.
        self.last_observation = (now, active_direction, fraction, self.generation)
        # Covers the supported 90s delay plus >5 time constants at tau128.
        self.history = [(max(start, now - 900.), end, direction, power, generation)
                        for start, end, direction, power, generation in self.history if now - end <= 900.]

    def output_edge(self, now, direction, output):
        # An enabled readback is available before the next PV poll. Without
        # accounting this edge, an entire one-second pulse can disappear from
        # identification history. This adds no invented sensor observations.
        self._account_output(now, direction, output)
        if self.pilot is not None and direction == self.pilot["direction"] and output > 0:
            self.pilot["power_samples"] += 1

    def adapt_moisture_loss(self, now, measured_rate, dt):
        """Track local passive loss after identifying the actuator.

        Loss measured early in an approach is not the loss at 70%RH. Holding
        an old drift constant biases the predicted mist tail and strands the
        controller below target even when its integral is asking for more.
        """
        if (self.kind != "humidity" or not self.fits or not 0 < dt <= 10
                or not self.quiet_environment(now)):
            return
        delivered_rate = 0.
        for start,end,direction,power,generation in self.history:
            fit = self.models.get((generation,direction)) or (self.fits.get(direction) if generation == self.generation else None)
            if fit is None or self._fit_untrusted(fit) or power <= 0:
                continue
            if direction>0:
                curve=self._mist_response_curve([now,now+.1],[(start,end,power)],fit)
                delivered_rate+=(curve[1]-curve[0])/.1
            else:
                age,length=max(0.,now-start),end-start
                rate=(self._effect(age+.1,fit["delay_s"],fit["tau_s"],length)
                      -self._effect(age,fit["delay_s"],fit["tau_s"],length))/.1
                delivered_rate+=direction*power*fit["gain"]*rate
        limit=.5 if any(f.get("reference_transfer") for f in self.fits.values()) else .25
        loss = max(-limit,min(limit,measured_rate-delivered_rate))
        alpha = -math.expm1(-dt/90.)
        for direction,fit in self.fits.items():
            if not self._fit_untrusted(fit):
                if direction<0:
                    reference=self._dry_drift_reference(fit)
                    fit["drift_per_s"]=reference
                    intervals=[(max(a,now-90.),min(b,now),d,p) for a,b,d,p,g in self.history if b>now-90.]
                    coverage=sum(max(0.,b-a) for a,b,d,p in intervals)
                    if (coverage<85. or any(p>0 and d for a,b,d,p in intervals)
                            or self.mist_response_pending(now) or abs(self.pending_effect(now))>.05):
                        continue
                else:
                    intervals=[(max(a,now-90.),min(b,now),d,p) for a,b,d,p,g in self.history if b>now-90.]
                    coverage=sum(max(0.,b-a) for a,b,d,p in intervals)
                    if (coverage<85. or any(p>0 and d for a,b,d,p in intervals)
                            or self.mist_upper_pending(now,fit)>.05 or abs(self.pending_effect(now,-1))>.05):
                        continue
                fit["drift_per_s"] += alpha*(loss-fit["drift_per_s"])
                fit["passive_drift_confirmed"] = True
                if direction<0:
                    fit["off_observed_drift_per_s"]=fit["drift_per_s"]
                    fit["passive_drift_observed_at"]=now

    def sample(self, now, pv, active_direction, output, allowed):
        if self.kind=="humidity":
            incoming=self.usable_fit(1)
            if incoming is not None:self._seed_legacy_mist_commitments(now,incoming)
            self.mist_r32_sample_seen=True
        self.latest_pv = pv
        self.last_feedback_observation=(now,bool(allowed),self.generation,self.command_target,pv)
        fraction = max(0., min(1., output / 100.)) if active_direction else 0.
        self._account_output(now, active_direction, output)
        self._service_observe(now,pv,allowed)
        self.validate_misting(now,pv)
        self.validate_drying(now, pv, active_direction, output)
        self.validate_heating(now,pv,active_direction)
        self.observe_drying_feedback(now)
        pilot = self.pilot
        if pilot is None:
            return
        pilot["total_samples"] += 1
        pilot["allowed_samples"] += int(bool(allowed))
        if allowed:
            if pilot.get("last_allowed") is None or now - pilot["last_allowed"] > 10:
                pilot["fit_start"] = now
            pilot["last_allowed"] = now
        else:
            pilot["last_disallowed"] = now
        pilot.setdefault("allowed_history", []).append((now, bool(allowed)))
        pilot["allowed_history"] = [(t, ok) for t, ok in pilot["allowed_history"] if now - t <=
            (900. if self.kind=="humidity" and pilot["direction"]>0 and pilot.get("prediction_only_observation") else 300.)]
        pilot["samples"].append((max(0., now - pilot["start"]), pv))
        if len(pilot["samples"]) > 161:
            # Retain the whole causal time span with bounded work/memory.
            pilot["samples"] = pilot["samples"][::2]
        if active_direction == pilot["direction"] and fraction > 0:
            pilot["power_samples"] += 1
        observation_s = 15. if pilot.get("reacquiring") else 45.
        normal=pilot.get("normal_output_observation",False)
        if ((normal and now-pilot["start"]>=60.
                or pilot["phase"] == "observe" and now - pilot["off_time"] >= observation_s)
                and (pilot["next_fit_at"] is None or now >= pilot["next_fit_at"])):
            allowed_window = [ok for t, ok in pilot["allowed_history"] if t >= pilot.get("fit_start", pilot["start"])]
            enough_clean_samples = len(allowed_window) >= 20 and sum(allowed_window) >= .9 * len(allowed_window)
            pilot["clean_window"] = bool(pilot["identifiable"] and enough_clean_samples)
            self.last_fixed_mist_execution_candidate=None
            kernel_due=pilot.get('next_kernel_fit_at',pilot.get('next_fit_at'))
            current=self.fits.get(1)
            net=current.get('mist_conditional_net_proof') if current else None
            net_refresh_only=bool(self.kind=='humidity' and pilot['direction']>0
                and kernel_due is not None and now<kernel_due and self.mist_prediction_confident(current)
                and isinstance(net,dict) and net.get('available') and net.get('generation')==self.generation
                and tuple(net.get('fit_identity',()))==self._mist_fit_identity(current))
            if self.kind=='humidity' and pilot['direction']>0 and not net_refresh_only:
                pilot['next_kernel_fit_at']=now+(120. if normal else 15.)
            fitted = self._fit(pilot) if pilot["identifiable"] and enough_clean_samples else None
            if self.kind=='humidity' and pilot['direction']>0 and pilot['identifiable'] and enough_clean_samples:
                self._mist_bridge_validate(now,pilot)
            fixed_accepted=(self._accept_fixed_mist_execution(now,getattr(self,'last_fixed_mist_execution_candidate',None))
                            if self.kind=='humidity' and pilot['direction']>0 else None)
            if fitted is None and self.kind=="humidity" and pilot["direction"]>0:
                rejection=getattr(self,"last_mist_kernel_rejection",None);previous=self.fits.get(1)
                if (rejection and rejection["at"]==now and rejection["generation"]==self.generation
                        and previous is not None and tuple(rejection["fit_identity"])==self._mist_fit_identity(previous)
                        and fixed_accepted!=self._mist_fit_identity(previous)):
                    self._refute_mist_kernel(now,previous,"New identifiable actual input fails fixed kernel versus frozen TRAIN null baseline",
                        challenge_intervals=rejection['new_training_intervals'])
            if net_refresh_only:
                if fitted is not None:
                    self.last_mist_provisional_fit=dict(fitted,deferred_at=now,
                        activation_status='NET_refresh_only_freefit_activation_deferred')
                if fixed_accepted is not None:self.warning=''
                self._schedule_mist_observation_fit(now,pilot,normal,False)
                return
            if fitted is not None:
                fitted["learned_target"] = pilot["target"]
                if (self.kind=="humidity" and pilot["direction"]>0 and pilot["generation"]==self.generation
                        and not self.mist_prediction_confident(self.fits.get(1))):
                    self.ensure_mist_verification(now,fitted,pilot)
                if (self.kind=="humidity" and pilot["direction"]>0 and pilot["generation"]==self.generation
                        and fitted.get("mist_prediction_proof",{}).get("kind")=="chronological_novel_heldout_response"):
                    train=fitted["mist_waveform_proof"]
                    ids={(r["enabled_at"],r["off_at"],self.generation) for r in train["requests"]}
                    ids.update((r[0],r[1],r[4]) for r in fitted["mist_heldout_waveform_proof"]["requests"])
                    self._support_mist_request_history(fitted,[r for r in getattr(self,"mist_request_records",[]) if
                        (r[0],r[1],r[4]) in ids],now)
                    verification=getattr(self,"mist_verification",None)
                    if verification is not None:verification.update(closed=True,verified_at=now)
                previous = self.fits.get(pilot["direction"])
                confirmation=fitted.get("mist_kernel_confirmation_candidate")
                if (self.kind=="humidity" and pilot["direction"]>0 and pilot["generation"]==self.generation
                        and previous is not None and confirmation
                        and tuple(confirmation["previous_identity"])==self._mist_fit_identity(previous)):
                    if confirmation["consistent"]:
                        maximum=self.mist_training_input_limit(fitted)
                        if maximum>0.:
                            fitted["mist_prediction_proof"]=dict(kind="chronological_response_confirmation",available=True,
                                fit_identity=self._mist_fit_identity(fitted),generation=self.generation,
                                validated_at=now,max_input_s=maximum,predecessor_identity=self._mist_fit_identity(previous),
                                actual_training_intervals=confirmation["actual_intervals"])
                            verification=getattr(self,"mist_verification",None)
                            if verification is not None:verification.update(closed=True,verified_at=now)
                            self._support_mist_request_history(fitted,[r for r in getattr(self,"mist_request_records",[]) if
                                r[4]==self.generation and r[0]>=confirmation["postfit_after"]
                                and r[1]+fitted["delay_s"]+2.*fitted["tau_s"]<=fitted["training_end"]],now)
                    elif self.mist_prediction_confident(previous) and fixed_accepted!=self._mist_fit_identity(previous):
                        self._refute_mist_kernel(now,previous,"Independent mature actual-input response contradicts prior kernel",
                            open_resource=not self.mist_prediction_confident(fitted),
                            challenge_intervals=confirmation['actual_intervals'])
                if (self.kind=='humidity' and pilot['direction']>0 and pilot['generation']==self.generation
                        and previous is not None and fixed_accepted==self._mist_fit_identity(previous)
                        and self.mist_prediction_confident(previous) and not self.mist_prediction_confident(fitted)):
                    # This sample just validated the operational predictor on
                    # new real input. A provisional alternative is not a veto.
                    self.last_mist_provisional_fit=dict(fitted,deferred_at=now,
                        retained_operational_identity=self._mist_fit_identity(previous),
                        activation_status='unconfirmed_alternative_current_kernel_validated')
                    self.warning=''
                    self._schedule_mist_observation_fit(now,pilot,normal,True)
                    return
                if previous is not None and self._fit_untrusted(previous):
                    self.fit_archive.append(dict(direction=pilot["direction"], generation=self.generation,
                                                 archived_at=now, fit=dict(previous)))
                    self.fit_archive = self.fit_archive[-8:]
                if (self.kind=="humidity" and pilot["direction"]>0 and pilot["generation"]==self.generation
                        and previous is not None and self.mist_prediction_confident(previous)
                        and previous.get("mist_execution_proof")):
                    candidates=[f for f in getattr(self,"mist_response_candidates",[]) if self._mist_fit_identity(f)!=self._mist_fit_identity(previous)]
                    self.mist_response_candidates=(candidates+[previous])[-8:]
                self.models[(pilot["generation"], pilot["direction"])] = fitted
                if pilot["generation"] == self.generation:
                    self.fits[pilot["direction"]] = fitted
                self.warning = ""
                if self.kind=="humidity" and pilot["direction"]>0:
                    epoch=getattr(self,"mist_acquisition_epoch",None)
                    if (epoch is not None and pilot["generation"]==self.generation
                            and fitted.get("acquisition_proof_after",float("-inf"))>=epoch["opened_at"]
                            and fitted.get("acquisition_training_input_s",0.)>0.
                            and fitted.get("training_end",float("-inf"))>epoch["opened_at"]):
                        epoch.update(closed=True,closed_at=now,terminal=False,
                            accepted_fit_identity=self._mist_fit_identity(fitted))
                if (self.kind=="humidity" and pilot["direction"]>0 and normal
                        and pilot["generation"]==self.generation and self.fits.get(1) is fitted
                        and not self._fit_untrusted(fitted) and not self.mist_prediction_confident(fitted)):
                    # A statistical fit is not yet execution authority. Keep
                    # its genuine observer so already delivered post-TRAIN
                    # input can mature without requiring another ON command.
                    self._schedule_mist_observation_fit(now,pilot,normal,True)
                else:
                    self.pilot = None
            else:
                # Keep measured history through bounded repeat corrections.
                # A delayed tail cannot be attributed solely to the next pulse.
                self.warning = ("Response is unconfirmed; collecting output response"
                                if pilot["identifiable"] and enough_clean_samples else
                                "Collecting synchronized temperature and humidity data")
                observed_dry = (pilot["direction"] < 0 and self.kind == "humidity"
                                and self.drying_feedback_observed(now,pv))
                if observed_dry:
                    pilot["unsupported"] = False
                    self.warning = "Drying model unconfirmed; using measured feedback"
                elif normal:
                    self.warning=("Heating prediction unconfirmed; using ordinary feedback" if self.kind=="temperature"
                                  else "Mist prediction unconfirmed; observing ordinary corrections")
                elif pilot["clean_window"] and (
                        self.kind=="humidity" and pilot["direction"]>0 and
                            (self.mist_acquisition_closed_without_predictor()
                             or self.mist_acquisition_usage()[0]>=MIST_UNKNOWN_ON_BUDGET_S
                             or self.mist_acquisition_usage()[1]>=math.ceil(MIST_UNKNOWN_ON_BUDGET_S/self.mist_unknown_quantum_s))
                        or not (self.kind=="humidity" and pilot["direction"]>0)
                            and pilot.get("clean_retries",0)>=8):
                    pilot["unsupported"] = True
                    self.warning = "Response remains unconfirmed after bounded corrections; inspect the actuator before retrying"
                self._schedule_mist_observation_fit(now,pilot,normal,True)

    def mist_positive_rise_bound(self,now,pv,fit):
        # Advisory upper only: unmodelled rising moisture must not disappear
        # when a NET baseline is retired. Raw + every available lagged thermal
        # nuisance must agree on positive motion; this is not gain/load proof.
        if not fit or not fit.get('mist_net_untrusted'):return 0.
        points=[(t,v) for t,v in self.motion_samples if 0.<=now-t<=30.]
        if (len(points)<10 or now-points[0][0]<20. or now-points[-1][0]>3.
                or any(b[0]-a[0]>3. for a,b in zip(points,points[1:]))):return 0.
        evidence=self._mist_thermal_delta(points[0],now,pv)
        if evidence is None or evidence[1]>1.:return 0.
        noise=max(.1,3.*fit.get('rmse',0.),3.*fit.get('validation_rmse',0.))
        rate=max(0.,(min(evidence[0])-noise)/(now-points[0][0]))
        return rate*max(8.,fit['delay_s']+fit['tau_s'])

    def forecast(self, now, pv, selected_direction, *, model_override=None):
        fit = model_override or self.usable_fit(selected_direction)
        if fit is None:
            return None
        # Drift and the integrated outstanding dose must use the same extended
        # response horizon, otherwise slow actuators acquire a false steady bias.
        horizon = max(8., fit["delay_s"] + fit["tau_s"])
        net=self._mist_current_net_proof(now,fit) if self.kind=='humidity' and selected_direction>0 else None
        if net is not None:
            horizon=net['horizon_s']
            increment=self.pending_effect(now,for_prediction=True,positive_model_override=model_override,horizon_s=horizon)
            return pv+net['rate_center_per_s']*horizon+increment+self.mist_positive_rise_bound(now,pv,fit)
        pending_effect = self.pending_effect(now,for_prediction=True,positive_model_override=model_override)
        drift=(0. if self.kind=="humidity" and selected_direction>0 and fit.get("mist_net_untrusted")
               else fit["drift_per_s"])
        rise=(self.mist_positive_rise_bound(now,pv,fit)
              if self.kind=='humidity' and selected_direction>0 else 0.)
        return pv + drift * horizon + pending_effect + rise

    def pending_effect(self, now, only_direction=None, retired_only=False,for_prediction=False,positive_model_override=None,horizon_s=None):
        pending_effect = 0.
        for start, end, direction, fraction, generation in self.history:
            if only_direction is not None and direction != only_direction:
                continue
            if retired_only and generation == self.generation:
                continue
            model = (positive_model_override if positive_model_override is not None and direction>0 and generation==self.generation else
                     self.fits.get(direction) if generation == self.generation else self.models.get((generation, direction)))
            if model is None or not fraction:
                continue
            if for_prediction and model.get("temperature_context_rejected"):
                continue  # Retained only as an uncertain tail budget, not a PV prediction.
            if self.kind=="humidity" and direction>0:
                parts=self._mist_input_parts(model,start,end,fraction)
            else:parts=[(start,end,fraction,model,False)]
            for a,b,p,kernel,fixed in parts:
                if model.get("prediction_rejected") and not fixed:continue
                length=b-a;delivered=self._effect(max(0.,now-a),kernel["delay_s"],kernel["tau_s"],length)
                remaining=(max(0.,length-delivered) if horizon_s is None else
                           max(0.,self._effect(max(0.,now+horizon_s-a),kernel['delay_s'],kernel['tau_s'],length)-delivered))
                pending_effect+=direction*kernel["gain"]*p*remaining
        return pending_effect

    def unknown_mist_pending(self, now):
        # The existing provisional8RH/s,90sdelay/90stail envelope is an
        # uncertainty budget, not an identified actuator model or energy ledger.
        return sum(8.*p*max(0.,b-a-self._effect(max(0.,now-a),90.,90.,b-a))
                   for a,b,d,p,g in self.history if d==1 and p>0)


    def gate(self, requested, active_direction, now, *, pulse_s=5.0, mist_dose_plan=None):
        pilot = self.pilot
        valid_plan=bool(isinstance(mist_dose_plan,dict) and mist_dose_plan.get("at")==now
            and mist_dose_plan.get("direction")==requested==1
            and mist_dose_plan.get("target")==self.command_target
            and mist_dose_plan.get("generation")==self.generation
            and mist_dose_plan.get("pv")==self.latest_pv
            and mist_dose_plan.get("dose_s")==pulse_s
            and isinstance(mist_dose_plan.get("allowed"),bool))
        mist_headroom_allowed=mist_dose_plan["allowed"] if valid_plan else None
        if valid_plan and mist_dose_plan.get('raw_feedback_service') and mist_headroom_allowed:
            if abs(self.pending_effect(now,-1))>.1:return 0,'wait_prior_response'
            return requested,'raw_feedback_service'
        if pilot is not None and pilot.get("normal_output_observation"):
            if self.kind=="humidity" and self.usable_fit(1) is None:
                pilot["normal_output_observation"]=False;pilot["next_fit_at"]=now+15.
            else:return requested,None
        if (self.kind == "humidity" and pilot is not None and pilot["direction"] < 0
                and pilot["phase"] == "observe" and not active_direction and requested > 0
                and self.latest_pv is not None and self.drying_feedback_observed(now,self.latest_pv)):
            rate = self.local_rate(now)
            if now-pilot["off_time"] < 30. or rate is None or rate < -.002:
                return 0,"dry_coast_to_target"
            # The observed dry tail has settled. Its old identification pilot
            # must not veto a necessary opposite correction indefinitely.
            self.pilot = None
            return requested,"dry_response_settled"
        if self.kind == "humidity" and (requested < 0 or active_direction < 0):
            if self.mist_response_pending(now):
                return 0, "wait_prior_response"
            if (self.latest_pv is not None and self.drying_feedback_observed(now,self.latest_pv)
                    and self.usable_fit(-1) is None):
                # An observed net response can support bounded feedback while
                # a causal fit is unconfirmed. The controller still owns dose,
                # OFF dwell, coast, raw limits and rest policy.
                return requested, None
        if (pilot is not None and pilot.get("reacquiring")
                and self._fit_untrusted(self.fits.get(pilot["direction"]))):
            # Relearning observes ordinary local-rate control; it must not add
            # a new 180s pause or manufacture a calibration pulse.
            return requested, None
        if pilot is not None:
            if self.kind == "humidity" and pilot["direction"] < 0 and requested < 0:
                distance = (self.latest_pv-self.command_target
                            if self.command_target is not None and self.latest_pv is not None else 0.)
                rates = [self.local_rate(now,span) for span in (20.,60.)]
                fall_rate = max([0.]+[-rate for rate in rates if rate is not None])
                reserve = max(8.,45.*fall_rate+2.)
                if (distance > reserve and not pilot.get("unsupported")
                        and abs(self.pending_effect(now,1)) <= .1):
                    # The dry-air pump can run continuously during bulk removal.
                    # This is permission for an already requested correction;
                    # it neither fabricates a fit nor resets the physical ledger.
                    return -1,"drying_approach"
            if pilot["phase"] == "observe":
                # Identification can be unavailable during a temperature ramp.
                # Preserve finite conservative control, with a long observation
                # window and no reversal or blind rapid stacking of unknown dose.
                distance = (pilot["direction"] * (self.command_target - self.latest_pv)
                            if self.command_target is not None and self.latest_pv is not None else 0.)
                if self.kind == "humidity" and self.environment_samples:
                    quiet_wait=(120. if pilot["direction"]<0 else
                                90. if self.environment_samples[-1][1]>=37. else 150.)
                    if now-pilot["off_time"]>=quiet_wait:
                        pilot["batch_pulse_base"]=pilot.get("powered_pulse_count",0)
                if (not active_direction and requested == -pilot["direction"]
                        and self._old_response_settled(now)):
                    # Demand can reverse with the same target. Retire only this
                    # settled identification observer; all actual input, debt
                    # and ordinary admission/output guards remain intact.
                    self.pilot = None
                    self.warning = "Previous response unconfirmed; observing the new direction"
                    return requested, "target_direction_reacquire"
                if (self.kind == "humidity" and pilot["direction"] > 0
                        and not active_direction and requested == 1
                        and now - pilot["off_time"] >= 15.
                        and pilot.get("powered_pulse_count",0)-pilot.get("batch_pulse_base",0) < 3
                        and not pilot.get("unsupported") and self.environment_samples):
                    # Conservative upper-dose budgets from the recorded warm
                    # and cool trials. Mist still in transit consumes budget;
                    # a distant target can progress without blind dose stacking.
                    upper_gain = 8.
                    pending = 0.
                    for start, end, direction, power, generation in self.history:
                        if direction == 1 and power > 0:
                            length = end-start
                            realized = self._effect(max(0., now-start), 90., 90., length)
                            pending += upper_gain*power*max(0.,length-realized)
                    if mist_headroom_allowed is True or (mist_headroom_allowed is None
                            and distance > pending + upper_gain*pulse_s + .75):
                        return 1, "bounded_mist_approach"
                if (self.kind=="humidity" and pilot["direction"]<0 and not active_direction
                        and requested==-1 and now-pilot["off_time"]>=30.
                        and pilot.get("powered_pulse_count",0)-pilot.get("batch_pulse_base",0)<3
                        and not pilot.get("unsupported") and self.environment_samples):
                    # First physical drying trial showed a modest response.
                    # Bound a batch using a deliberately generous 2 %RH/s
                    # unobserved-dose envelope, never a blind continuous run.
                    pending=0.
                    for start,end,direction,power,generation in self.history:
                        if direction==-1 and power>0:
                            length=end-start
                            realized=self._effect(max(0.,now-start),60.,60.,length)
                            pending+=2.*power*max(0.,length-realized)
                    if distance>max(20.,pending+2.*pulse_s+3.):
                        return -1,"bounded_dry_approach"
                if (not active_direction and requested == pilot["direction"]
                        and not (self.kind=="humidity" and requested>0
                            and (mist_headroom_allowed is False or mist_headroom_allowed is None
                                 and distance<=self.unknown_mist_pending(now)+8.*pulse_s+.75))
                        and now - pilot["off_time"] >= 180.
                        and not pilot.get("unsupported")
                        and distance > (.5 if self.kind == "temperature" else 1.)):
                    return requested, "bounded_response_retry"
                return 0, "observe_response"
            if now - pilot.get("pulse_start", pilot["start"]) >= pulse_s:
                return 0, "observe_first_pulse"
        if (not active_direction and requested in self.unknown_directions and requested not in self.fits
                and abs(self.pending_effect(now, -requested)) > (.05 if self.kind == "temperature" else .1)):
            return 0, "wait_prior_response"
        return requested, None


class SoftwarePairController:
    """PI demand with thermal anticipation and dwell-limited pulse allocation.

    Positive demand raises the controlled quantity, negative demand lowers it.
    The interlock remains the only authority that writes actual output commands.
    Integral learning freezes when enabled equipment reports zero output or
    identification is disallowed; this prevents claiming unobserved actuation.
    """

    def __init__(self, kind: str, *, tuning: ControlTuning | None = None):
        if kind not in TUNING:
            raise ValueError("Control kind must be temperature or humidity.")
        self.kind = kind
        self.tuning = tuning or TUNING[kind]
        self.reset()

    def seed_drying_observations(self, observations):
        """Replay verified prior-session measurements, without restoring demand.

        The caller verifies device/session identity, all-OFF shutdown and wall
        clock freshness. Times must already be rebased to this process's clock;
        no claimed gain, integral, permission or confidence flag is accepted.
        Validate the complete payload before changing any controller state.
        """
        if self.kind != "humidity" or not isinstance(observations,list) or len(observations)>2000:
            raise ValueError("Drying observations require a bounded humidity history")
        required = ("now","pv","temperature","output","direction")
        rows = []
        for row in observations:
            if (not isinstance(row,dict) or any(key not in row for key in required)
                    or any(isinstance(row[key],bool) or not isinstance(row[key],(int,float))
                           or not math.isfinite(row[key]) for key in required)):
                raise ValueError("Drying observations must contain finite measurements")
            stamp,pv,temperature,output,direction = (row[key] for key in required)
            if (not 0 <= pv <= 100 or not 0 <= temperature <= 200 or not 0 <= output <= 100
                    or direction not in (-1,0,1) or direction == 0 and output != 0
                    or rows and stamp <= rows[-1][0]):
                raise ValueError("Drying observations have invalid values or timestamps")
            rows.append((float(stamp),float(pv),float(temperature),float(output),int(direction)))
        if not rows:
            return dict(accepted=False,observations=0,drying_response_observed=False,reason="empty")
        if self.response_model.last_observation is not None or self.last_time is not None:
            raise ValueError("Drying observations may only seed a fresh controller")
        model = ActuatorResponseModel("humidity")
        for stamp,pv,temperature,output,direction in rows:
            if stamp < rows[-1][0]-900.:
                continue
            model.observe_environment(stamp,temperature)
            model.sample(stamp,pv,direction,output,False)
        # Do not bridge the stopped application's unobserved wall-clock gap.
        # Retain its confirmed intervals/tails and independently timed evidence.
        model.last_observation = None
        self.response_model = model
        observed = model.drying_feedback_observed(rows[-1][0],rows[-1][1])
        return dict(accepted=True,observations=len(rows),drying_response_observed=observed,
                    reason="measured_net_drying" if observed else "response_unconfirmed")

    def reset(self, *, preserve_response=False):
        retained = {}
        if preserve_response and hasattr(self, "response_model"):
            # Target edits change demand, not heat/moisture already in flight.
            retained = {key: getattr(self, key) for key in
                        ("response_model", "last_transition", "last_power_direction", "last_power_time",
                         "last_time", "last_pv", "slope", "response_samples")}
            for key in ("dry_power_since", "dry_off_since", "dry_rest_until"):
                retained[key] = getattr(self, key, None if key != "dry_rest_until" else 0.)
            retained["dry_load_follow"] = getattr(self,"dry_load_follow",None)
            retained["dry_unknown_retry"] = getattr(self,"dry_unknown_retry",None)
            retained["heat_policy_revision"] = getattr(self,"heat_policy_revision",0)
            for key,default in (("mist_host_timed_capability",None),("mist_timed_off_samples",[]),
                                ("mist_observed_startup_window_s",None)):
                retained[key]=getattr(self,key,default)
            retained["mist_host_quantum_s"] = getattr(self,"mist_host_quantum_s",1.)
            retained["mist_off_delay_s"] = getattr(self,"mist_off_delay_s",0.)
            retained["mist_short_off_delay_s"] = getattr(self,"mist_short_off_delay_s",None)
            retained["mist_inferred_off_delay_s"] = getattr(self,"mist_inferred_off_delay_s",None)
            retained["mist_typed_off_samples"] = getattr(self,"mist_typed_off_samples",[])
            retained["mist_short_witness_evidence"] = getattr(self,"mist_short_witness_evidence",())
            retained["mist_completed_timing_requests"] = getattr(self,"mist_completed_timing_requests",[])
            retained["mist_failed_power_attempts"] = getattr(self,"mist_failed_power_attempts",0)
            retained["mist_normal_feedback_gap_s"] = getattr(self,"mist_normal_feedback_gap_s",1.)
            retained["mist_host_startup_grace_s"] = getattr(self,"mist_host_startup_grace_s",5.)
            for key,default in (("mist_native_thermal_startup_ready",False),
                                ("mist_native_thermal_startup_policy",None),
                                ("mist_native_thermal_startup_scope",None),
                                ("mist_native_thermal_startup_reason",None)):
                retained[key]=getattr(self,key,default)
            for key,default in (("heating_steady_off_s",HEATING_STEADY_OFF_S),
                                ("humidifying_off_s",5.),("drying_off_s",10.)):
                retained[key]=getattr(self,key,default)
        self.target = None
        self.last_time = self.last_pv = None
        self.slope = self.integral = self.credit = 0.
        self.credit_direction=None
        self.direction_credits={}
        self.direction = 0
        self.last_transition = None
        self.output_pending_since = None
        self.response_seen = False
        self.response_samples = 0
        self.response_origin = None
        self.gain_estimate = None
        self.gain_estimates = {-1: None, 1: None}
        self.last_reported_direction = 0
        self.last_power_direction = 0
        self.last_power_time = None
        self.prior_direction = 0
        self.opposite_demand_since = None
        self.opposite_demand_direction = 0
        self.coast_until = 0.
        self.dry_power_since = None
        self.dry_off_since = None
        self.dry_rest_until = 0.
        self.dry_authority_s = 30.
        self.dry_load_follow = None
        self.dry_unknown_retry = None
        self.heat_policy_revision = 0
        self.mist_host_timed_capability=None
        self.mist_requested_execution_mode=None
        self.mist_selected_execution_mode=None
        self.mist_active_execution_mode=None
        self.mist_timed_off_samples=[]
        self.mist_observed_startup_window_s=None
        self.mist_host_quantum_s=1.  # Only a capable host may explicitly lower this.
        self.mist_active_dose_s=None
        self.mist_active_bridge_enabled=False
        self.mist_active_service_enabled=False
        self.mist_active_shape_unconfirmed=None
        self.mist_off_delay_s=0.
        self.mist_short_off_delay_s=None  # Ambiguous legacy bound; never typed proof.
        self.mist_inferred_off_delay_s=None
        self.mist_typed_off_samples=[]
        self.mist_short_witness_evidence=()
        self.mist_active_timing_context=None
        self.mist_completed_timing_requests=[]
        self.mist_failed_power_attempts=0
        self.mist_host_startup_grace_s=5.
        self.mist_native_thermal_startup_ready=False
        self.mist_native_thermal_startup_policy=None
        self.mist_native_thermal_startup_scope=None
        self.mist_native_thermal_startup_reason=None
        self.heating_steady_hold=False
        self.heating_steady_off_s=HEATING_STEADY_OFF_S
        self.humidifying_off_s=5.
        self.drying_off_s=10.
        self.response_model = ActuatorResponseModel(self.kind)
        self.diagnostics = {}
        self.__dict__.update(retained)

    def transition(self, direction: int, now: float, *, reported_output=None):
        if direction not in (-1, 0, 1):
            raise ValueError("Direction must be -1, 0 or 1.")
        old_mist=(self.kind=="humidity" and direction==0 and self.direction>0)
        old_plan=getattr(self,"mist_active_dose_s",None)
        old_enable=self.last_transition
        old_positive=getattr(self,"mist_power_started_at",None)
        old_timing=getattr(self,"mist_active_timing_context",None)
        old_mode=getattr(self,'mist_active_execution_mode',None) or ('SHORT' if old_plan is not None and old_plan<1. else 'NORMAL')
        bridge=getattr(self.response_model,'mist_context_bridge',None)
        bridge_request=(bridge['requests'][-1] if isinstance(bridge,dict) and bridge.get('requests') else None)
        if self.kind=='humidity' and direction>0:
            plan=getattr(self,'mist_admission_plan',None)
            matched=bool(plan and plan.get('context_bridge') and bridge_request is not None
                and bridge_request.get('enabled_at') is None and bridge_request['decision_at']==plan['at']
                and plan['generation']==self.response_model.generation and plan['target']==self.target)
            self.mist_active_bridge_enabled=matched
            if matched:bridge_request['enabled_at']=now
        service=getattr(self.response_model,'mist_feedback_service',None)
        service_request=(service['records'][-1] if isinstance(service,dict) and service.get('records') else None)
        if self.kind=='humidity' and direction>0:
            plan=getattr(self,'mist_admission_plan',None)
            matched=bool(plan and plan.get('raw_service') and service_request is not None
                and service_request.get('enabled_at') is None and service_request['reserved_at']==plan['at']
                and plan['target']==self.target and plan['generation']==self.response_model.generation)
            self.mist_active_service_enabled=matched
            if matched:service_request['enabled_at']=now
            if matched and service_request.get('far_lane'):
                # One-way once permitted: overlapping DEVELOPMENT water cannot join,
                # validate or later restore a clean cohort. Only records reserved
                # after quarantine may relearn. An unenabled permission spoils nothing.
                self.response_model._service_revoke(service,now);service['relearn_after']=now+MIST_FAR_QUARANTINE_S
                far=service['far_lane'];far.update(pulses=far['pulses']+1,development=True,
                    quarantine_until=now+MIST_FAR_QUARANTINE_S)
                if far.get('coast_since') is not None:far.update(coast_since=None,changed_at=now)
            for old in service['records'] if isinstance(service,dict) else []:
                if (old is not service_request or not matched) and not old.get('closed'):
                    old['whole']=False;old['monitor_superseded']=True
                    if matched and service_request.get('far_lane'):old['far_lane_preempted_at']=now
        if old_mist and getattr(self,'mist_active_service_enabled',False) and service_request is not None:
            if service_request.get('enabled_at')==old_enable:service_request['off_at']=now
        if old_mist and getattr(self,'mist_active_bridge_enabled',False) and bridge_request is not None:
            if bridge_request.get('enabled_at')==old_enable:bridge_request['off_at']=now
        if (old_mist and old_plan is not None and old_mode=='NORMAL' and self.last_time is not None
                and self.diagnostics.get("requested_direction")==0):
            self.mist_off_delay_s=max(getattr(self,"mist_off_delay_s",0.),now-self.last_time)
        if self.kind=="humidity" and direction<0 and self.direction!=-1:
            state=self.dry_load_follow
            if state and state.get("context_reacquiring") and state.get("context_acquisition") is not None:
                acquisition=state["context_acquisition"]
                self._record_acquisition_attempt(acquisition,now)
            elif self.dry_unknown_retry is not None and self.dry_unknown_retry.get("retrying"):
                acquisition=self.dry_unknown_retry
                acquisition["attempts_without_progress"]=acquisition.get("attempts_without_progress",1)+1
                acquisition["last_retry_at"]=now
        if old_mist and old_mode=='TIMED_LONG':
            self._record_mist_normal_onset()
        if old_mist:
            for record in getattr(self.response_model,"mist_commitments",[]):
                if record["enabled_at"]==old_enable:record["off_at"]=now
            self.response_model.mist_shape_unconfirmed=bool(getattr(self,"mist_active_shape_unconfirmed",False))
        self.response_model.transition(direction, now, self.last_pv)
        self.mist_active_shape_unconfirmed=(bool(getattr(self.response_model,"mist_shape_unconfirmed",False))
                                             if self.kind=="humidity" and direction>0 else False)
        self.mist_power_started_at = (float(now) if direction > 0 and reported_output is not None
                                      and reported_output > 0 else None)
        self.mist_active_dose_s=(getattr(self,"humidity_pulse_s",1.)
                                 if self.kind=="humidity" and direction>0 else None)
        self.mist_active_execution_mode=((getattr(self,'mist_requested_execution_mode',None) or self._mist_mode_for_dose(self.mist_active_dose_s))
                                         if self.kind=='humidity' and direction>0 else None)
        self.mist_active_timing_context=(self._mist_timing_context(self.mist_active_execution_mode)
                                         if self.kind=='humidity' and direction>0 else None)
        if self.kind=="humidity" and direction>0:
            self.mist_active_predictor=(getattr(self,'mist_selected_predictor',None) if getattr(self,'mist_current_fit',False) else None)
            self.response_model.mist_active_request=(now,self.mist_active_dose_s,self.response_model.generation)
            if getattr(self,"mist_current_fit",False):
                self.response_model._remember_mist_commitment(now,self.mist_active_dose_s,
                    getattr(self,"mist_selected_predictor",None) or self.response_model.usable_fit(1),
                    getattr(self,"mist_selected_execution_limit",None),getattr(self,'mist_selected_execution_minimum',None),
                    getattr(self,'mist_selected_execution_mode',None),getattr(self,'mist_selected_execution_context',None))
        if reported_output is not None:
            self.response_model.output_edge(now, direction, reported_output)
            self._track_dry_power(now, direction, reported_output)
        if old_mist and old_enable is not None and reported_output is not None:
            power=sum(max(0.,min(b,now)-max(a,old_enable))*p
                      for a,b,d,p,g in self.response_model.history if d==1 and p>0)
            if power>0.:
                if (old_timing is not None and old_positive is not None
                        and old_plan is not None and (0.<old_plan<1. or old_mode=='TIMED_LONG')):
                    completed=dict(enable_at=old_enable,first_positive_at=old_positive,
                        requested_s=old_plan,context=old_timing,confirmed_off_at=now,
                        startup_window_s=getattr(self,'mist_observed_startup_window_s',max(0.,old_positive-old_enable)),
                        execution_mode=old_mode)
                    self.mist_completed_timing_requests=(getattr(self,"mist_completed_timing_requests",[])+[completed])[-32:]
                self.mist_failed_power_attempts=0
                if isinstance(old_plan,(int,float)) and not isinstance(old_plan,bool) and math.isfinite(old_plan) and old_plan>0.:
                    records=getattr(self.response_model,"mist_request_records",[])
                    records.append((old_enable,now,old_plan,power,self.response_model.generation))
                    self.response_model.mist_request_records=[r for r in records if now-r[1]<=900.]
                    self._record_mist_execution(now,old_enable,old_positive,old_plan,old_timing,power)
            else:self.mist_failed_power_attempts=getattr(self,"mist_failed_power_attempts",0)+1
            self.response_model.mist_active_request=None
        indicated=getattr(self.response_model,'mist_indicated_feedback',None)
        if self.kind=='humidity' and isinstance(indicated,dict) and indicated['requests']:
            row=indicated['requests'][-1]
            if old_mist and row.get('enabled_at')==old_enable:row['off_at']=now
            plan=getattr(self,'mist_admission_plan',None)
            if (direction>0 and isinstance(plan,dict) and plan.get('indicated_feedback')
                    and row.get('enabled_at') is None and row['reserved_at']==plan['at']
                    and row['generation']==self.response_model.generation and row['target']==self.target):
                row['enabled_at']=now
        self.direction = direction
        self.last_transition = float(now)
        if self.kind=='humidity' and direction==0:
            self.mist_active_bridge_enabled=False;self.mist_active_service_enabled=False
        if self.kind=="humidity" and direction>0 and reported_output is not None and reported_output>0:
            self._record_mist_normal_onset()

    def _dry_start_hold(self,now,pv,target):
        """Reason a new DRY start may wait. It never delays an OFF or hides a fault."""
        excess=pv-target
        if excess<DRY_START_BAND_RH:return 'dry_within_band'
        model=self.response_model
        rates=[model.local_rate(now,span) for span in (20.,60.)]
        if (excess<2.*DRY_URGENT_RH and all(rate is not None and rate<0. for rate in rates)
                and pv+max(rates)*DRY_COAST_HORIZON_S<=target+.25):return 'dry_passive_coast'
        # Clock from the first known non-positive feedback after DRY: an observation
        # gap can end positive history long before OFF was actually known. No known
        # DRY means a cold start, which keeps only the hard actuator floors.
        known=[b for a,b,d,p,g in model.history if d<0 and p>0.]
        if self.last_power_direction<0 and self.last_power_time is not None:known.append(self.last_power_time)
        if excess<DRY_URGENT_RH and known:
            off=now if self.dry_off_since is None else self.dry_off_since
            if now-max([off]+known)<DRY_RESTART_MIN_S:return 'dry_restart_coalesce'
        return None

    def _track_dry_power(self, now, direction, reported_output):
        if self.kind != "humidity":
            return
        if direction == -1 and reported_output > 0:
            if self.dry_power_since is None:
                beginning = now
                # Recover a confirmed ongoing run during hot migration. Do not
                # infer power from permission or bridge a missing readback gap.
                for start, end, d, power, _ in reversed(self.response_model.history):
                    if d != -1 or power <= 0 or abs(end-beginning) > 3.:
                        break
                    beginning = start
                self.dry_power_since = beginning
            self.dry_off_since = None
        else:
            self.dry_power_since = None
            if self.dry_off_since is None:
                self.dry_off_since = now
            if self.dry_rest_until:
                self.dry_rest_until = self.dry_off_since+DRY_PUMP_REST_S
                if now >= self.dry_rest_until:
                    self.dry_rest_until = 0.

    def _account_dry_load(self, now):
        state=self.dry_load_follow
        if state is None:
            return
        last=state.get("accounted_at",state["opened_at"])
        delivered=sum(max(0.,min(b,now)-max(a,last))*p
                      for a,b,d,p,g in self.response_model.history if d<0)
        state["powered_s"]=state.get("powered_s",0.)+delivered
        state["total_powered_s"]=state.get("total_powered_s",0.)+delivered
        state["accounted_at"]=now

    def _open_dry_load(self, now, target, reference, anchor=None):
        model=self.response_model
        self.dry_load_follow=dict(generation=model.generation,target=target,temperature=reference,
            anchor=anchor,integral_floor=max(-1.,self.integral-.15),opened_at=now,refills=0,
            powered_s=0.,total_powered_s=0.,accounted_at=now,maximum_relaxed_target=target,
            qualified_response_at=(model.dry_feedback_evidence or {}).get("response_at",now))

    def _dry_load_following(self, now, target):
        """One bounded error correction; replenish only on measured progress.

        This does not identify a plant gain. Raw RH still controls the loop;
        temperature-normalized series only prevent thermal motion from renewing
        an unproductive duty allowance. No calibration pulse is requested.
        """
        model=self.response_model
        state=self.dry_load_follow
        if state is not None:
            response_at=(model.dry_feedback_evidence or {}).get("response_at",float("-inf"))
            if (response_at>max(state.get("qualified_response_at",state["opened_at"]),state["opened_at"])
                    and 0.<=now-response_at<=120.):
                # A newly measured response renews a correction opportunity;
                # merely retaining old evidence or delivering power does not.
                # This avoids carrying exhausted debt through a successful hold.
                state.update(powered_s=0.,opened_at=now,qualified_response_at=response_at,
                             integral_floor=max(-1.,self.integral-.15))
        environment=model._environment_window(now)
        points=[(t,v) for t,v in model.motion_samples if now-t<=60.]
        if (len(points)<30 or points[-1][0]-points[0][0]<45.
                or any(not 0<b[0]-a[0]<=3. for a,b in zip(points,points[1:]))
                or not environment or (not model.quiet_environment(now) and not model.regulating_environment(now))
                or sum(v>target+.4 for _,v in points)<.9*len(points)):
            return False,None
        intervals=[(max(a,now-120.),min(b,now),d,p) for a,b,d,p,g in model.history if b>now-120.]
        coverage=sum(max(0.,b-a) for a,b,d,p in intervals)
        powered=sum(max(0.,b-a)*p for a,b,d,p in intervals if d<0)
        relaxed_goal=bool(state and target>state["target"]+.4
            and target>state.get("maximum_relaxed_target",state["target"])+.4)
        if coverage<60. or powered<4.5 and not relaxed_goal:
            return False,None
        reference=(state["temperature"] if state and state["generation"]==model.generation
                   else environment[-1][1])
        log_reference=model._log_saturation_pressure(reference)
        means=[sum(v for _,v in points)/len(points)]
        for lag in ((0.,10.,20.) if model.quiet_environment(now) else (0.,10.,20.,30.,45.,60.)):
            corrected=[];index=0
            for stamp,pv in points:
                query=stamp-lag
                while index+1<len(model.environment_samples) and model.environment_samples[index+1][0]<=query:
                    index+=1
                before,temperature=model.environment_samples[index]
                if query<before:return False,None
                if query!=before:
                    if index+1>=len(model.environment_samples):return False,None
                    after,following=model.environment_samples[index+1]
                    if not 0<after-before<=3.:return False,None
                    temperature+=(following-temperature)*(query-before)/(after-before)
                corrected.append(pv*math.exp(model._log_saturation_pressure(temperature)-log_reference))
            means.append(sum(corrected)/len(corrected))
        if state is None:
            self._open_dry_load(now,target,reference,means)
            state=self.dry_load_follow
        elif state["generation"]!=model.generation or state["target"]!=target:
            # Apply changes the goal, not the amount already spent without
            # progress. Rebase the comparison without renewing either budget.
            meaningful_relaxation=(target>state["target"]+.4
                and target>state.get("maximum_relaxed_target",state["target"])+.4)
            state.update(generation=model.generation,target=target,temperature=reference,anchor=means,
                         integral_floor=max(state["integral_floor"],self.integral-.15))
            if meaningful_relaxation:
                # A newly relaxed objective may be attainable after a harder
                # one failed. Grant it once; never erase cumulative delivered
                # power, nor re-arm by alternating previously tried targets.
                state.update(powered_s=0.,opened_at=now,maximum_relaxed_target=target)
        elif state["anchor"] is None:
            state["anchor"]=means
        elif min(a-b for a,b in zip(state["anchor"],means))>=.15:
            state.update(anchor=means,integral_floor=max(-1.,self.integral-.15),opened_at=now,
                         refills=state["refills"]+1,powered_s=0.)
        elif min(b-a for a,b in zip(state["anchor"],means))>=.05:
            # A rebound is worsening, not a refund. Compare subsequent real
            # improvement with that peak without renewing time/ON/I budgets.
            state["anchor"]=means
        state["integral_floor"]=min(state["integral_floor"],self.integral)
        return True,state["integral_floor"]

    def _reacquire_dry_context(self, now, target, pv, active_direction, blocked):
        """One finite correction opportunity after a genuinely settled T change.

        A new temperature invalidates gain, not actual delivered dose. An old
        wall deadline must not prohibit even the conservative unknown response
        policy in the new condition. Another such opportunity requires a new
        coherent measured drying response, never a temperature flip alone.
        """
        state=self.dry_load_follow
        model=self.response_model
        if self.kind!="humidity" or state is None:
            return False
        if state.get("context_reacquiring") and state.get("context_reacquired_at") is not None:
            self._prepare_context_acquisition(now,state)
        response_at=(model.dry_feedback_evidence or {}).get("response_at",float("-inf"))
        grant_at=state.get("context_reacquired_at")
        fit=model.usable_fit(-1)
        current_fit=bool(grant_at is not None and fit and grant_at<fit.get("fitted_at",float("-inf"))<=now
                         and fit.get("validation_kind")=="chronological_heldout"
                         and grant_at<fit.get("training_end",float("-inf"))<=fit["fitted_at"])
        if (grant_at is not None and ((response_at>grant_at
                and model.drying_feedback_observed(now,pv)) or current_fit)):
            state["context_reacquiring"]=False
            if current_fit:
                state["context_validated_fit_at"]=fit["fitted_at"]
        exhausted=self._dry_load_exhausted(now,state)
        environment=model._environment_window(now)
        stable=model.regulating_environment(now)
        if (exhausted and not active_direction and not blocked and stable and pv>target+.4
                and abs(environment[-1][1]-state["temperature"])>2.
                and (grant_at is None or response_at>grant_at)
                and model.usable_fit(-1) is None
                and not model.mist_response_pending(now)
                and abs(model.pending_effect(now,-1))<=.1):
            # Update only the finite correction budget. Historical power,
            # generations, pilots, rejected gains and pending tails are intact.
            state.update(opened_at=now,powered_s=0.,accounted_at=now,
                         temperature=environment[-1][1],anchor=None,
                         context_reacquired_at=now,context_reacquiring=True,
                         context_policy_revision=2,context_wall_deadline=now+900.,
                         context_acquisition=dict(started_at=now,last_retry_at=None,retrying=False,
                             attempts_without_progress=0,attempt_starts=[]))
        return bool(state.get("context_reacquiring"))

    @staticmethod
    def _record_acquisition_attempt(acquisition,stamp):
        starts=acquisition.setdefault("attempt_starts",[])
        if any(abs(stamp-old)<1e-6 for old in starts):return
        starts.append(float(stamp))
        acquisition["attempts_without_progress"]=acquisition.get("attempts_without_progress",0)+1
        acquisition["last_retry_at"]=max(stamp,acquisition.get("last_retry_at") or stamp)

    def _prepare_context_acquisition(self, now, state):
        grant=state["context_reacquired_at"]
        history=self.response_model.history
        starts=[];previous=0;end=None
        for a,b,d,p,g in history:
            if b<=grant:continue
            if d<0 and (previous>=0 or end is not None and a>end+1e-6):
                # A pruned first segment is not proof of another enable edge.
                if a>=grant and (end is not None or a<=grant):starts.append(a)
            previous,end=d,b
        legacy=state.get("context_policy_revision",0)<2
        if legacy or state.get("context_acquisition",{}).get("started_at")!=grant:
            deadline=state["opened_at"]+900.
            auth=LEGACY_DRY_CONTEXT_RECOVERY
            authorized=bool(legacy and auth and not state.get("legacy_recovery_used")
                and not self.direction and now>=deadline
                and auth["grant_min"]<=grant<=auth["grant_max"]
                and abs(state["opened_at"]-grant)<1e-6
                and abs(state.get("powered_s",0.)-auth["powered_s"])<.001
                and abs(state.get("total_powered_s",0.)-auth["total_powered_s"])<.001)
            # Legacy samples can miss a short zero-HOUT enable even with full
            # time coverage. Only reviewed operator evidence supplies credit.
            attempts=max(auth["prior_attempts"],len(starts)) if authorized else max(6,len(starts))
            acquisition=dict(started_at=grant,last_retry_at=max(starts) if starts else None,
                retrying=False,attempts_without_progress=attempts,attempt_starts=list(starts),
                attempt_limit=auth["attempt_limit"] if authorized else 6,
                legacy_attempt_source="operator_authorized" if authorized else "unknown_conservatively_exhausted")
            state.update(context_policy_revision=2,context_wall_deadline=deadline,
                         context_acquisition=acquisition)
            if authorized and state.get("powered_s",0.)<180. and attempts<acquisition["attempt_limit"]:
                state.update(legacy_recovery_used=True,legacy_recovery_authorization=auth["id"],
                    legacy_original_opened_at=state["opened_at"],legacy_original_deadline=deadline,
                    legacy_recovery_grant_at=grant,legacy_recovery_started_at=now,
                    legacy_recovery_deadline=now+900.)
        acquisition=state["context_acquisition"]
        for stamp in starts:self._record_acquisition_attempt(acquisition,stamp)

    @staticmethod
    def _dry_load_exhausted(now,state):
        deadline=state["opened_at"]+900.
        if state.get("context_reacquiring"):
            deadline=state.get("context_wall_deadline",deadline)
            if (state.get("legacy_recovery_used")
                    and state.get("legacy_recovery_grant_at")==state.get("context_reacquired_at")):
                deadline=state["legacy_recovery_deadline"]
        return state.get("powered_s",0.)>=180. or now>=deadline

    def _unknown_dry_request(self,now,pv,target,active,output,requested,effort,blocked,
                             state,remaining,on_reason,observe_reason,exhausted_reason):
        """Common warranted dose/observation allocation; attempts are ACK edges."""
        if remaining<=0. or state["attempts_without_progress"]>=state.get("attempt_limit",6) and not active:
            return (0,exhausted_reason) if requested<0 or active<0 or effort<0 else (requested,None)
        rates=[self.response_model.local_rate(now,span) for span in (20.,60.)]
        fall=min([0.]+[rate for rate in rates if rate is not None])
        coasting=fall<0 and pv+fall*90.<=target+.25
        if active:
            safe=not blocked and pv>target
            elapsed=now-self.dry_power_since if self.dry_power_since is not None else 0.
            limit=min(state.get("dose_limit_s",10.),remaining+elapsed)
            on=bool(safe and not coasting and self.dry_power_since is not None and elapsed<limit)
            if output<=0:
                start=state.get("last_retry_at")
                on=bool(safe and start is not None and now-start<DRY_ACQUISITION_CONFIRM_S)
            return (-1,on_reason) if on else (0,observe_reason)
        state["retrying"]=False
        known_off=(self.last_transition if self.direction==0 and self.last_transition is not None
                   else state["started_at"])
        last_power=max([b for a,b,d,p,g in self.response_model.history if d<0 and p>0]
                       or [min(state["started_at"],known_off)])
        last_attempt=state.get("last_retry_at")
        if (not blocked and not coasting and effort<0 and pv>target+1.
                and self.response_model.regulating_environment(now)
                and not self.response_model.mist_response_pending(now)
                and abs(self.response_model.pending_effect(now,-1))<=.1
                and now-max(last_power,last_attempt if last_attempt is not None else last_power)>=90.):
            state.update(retrying=True,dose_limit_s=min(remaining,max(10.,min(30.,8.*(pv-target)))))
            return -1,on_reason
        return (0,observe_reason) if requested<0 else (requested,None)

    def _cold_dry_retry(self, now, pv, target, active, output, requested, effort, blocked):
        """Finite warranted correction after an inconclusive startup dose.

        Observation freezes pulse credit; it must not permanently remove an
        already warranted retry. The original dose starts the clock/cost, even
        on hot migration. Goal edits and temperature changes never renew it.
        """
        if self.kind!="humidity":return requested,None
        model=self.response_model
        state=self.dry_unknown_retry
        pilot=model.pilot
        if (state is None and self.dry_load_follow is None and not active
                and model.fits.get(-1) is None and not model.drying_feedback_observed(now,pv)
                and pilot and pilot["direction"]<0 and pilot["phase"]=="observe"
                and pilot.get("pulse_count",1)==1 and pilot.get("reported_power_s",0.)<=6.):
            beginning=pilot["start"]
            spent=sum(max(0.,min(b,now)-max(a,beginning))*p for a,b,d,p,g in model.history if d<0)
            state=self.dry_unknown_retry=dict(started_at=beginning,powered_s=spent,
                accounted_at=now,last_retry_at=None,retrying=False)
        if state is None:return requested,None
        last=state["accounted_at"]
        state["powered_s"]+=sum(max(0.,min(b,now)-max(a,last))*p
                                for a,b,d,p,g in model.history if d<0)
        state["accounted_at"]=now
        state.setdefault("attempts_without_progress",max(1,pilot.get("pulse_count",1) if pilot else 1))
        self._observe_cold_dry_progress(now,state,pv)
        if model.usable_fit(-1) is not None or model.drying_feedback_observed(now,pv):
            return requested,None
        context=self.dry_load_follow
        if (context is not None and context.get("context_reacquiring")
                and context.get("context_reacquired_at") is not None
                and not self._dry_load_exhausted(now,context)):
            # The context gate already granted and bounded this correction.
            # Keep accounting its real power above; an exhausted old startup
            # budget cannot veto this route or demand proof before any power.
            return requested,None
        remaining=90.-state["powered_s"]+state.get("verified_powered_s",0.)
        if remaining<=0. or state["attempts_without_progress"]>=6 and not active:
            return (0,"unknown_dry_budget_exhausted") if requested<0 or active<0 or effort<0 else (requested,None)
        if active and not state["retrying"]:return requested,None
        return self._unknown_dry_request(now,pv,target,active,output,requested,effort,blocked,state,
            remaining,
            "bounded_cold_dry_retry","observe_response","unknown_dry_budget_exhausted")

    def _observe_cold_dry_progress(self, now, state, pv):
        """Raw progress at repeated thermal conditions; never a causal gain.

        Temperature is nuisance evidence, not a collocated RH correction truth.
        Require nonoverlapping raw RH bands over a full observed window, matched
        temperature means at every plausible lag, actual power, and an OFF tail.
        """
        model=self.response_model
        if not model.regulating_environment(now) or model.mist_response_pending(now):return
        points=[(t,v) for t,v in model.motion_samples if 0<=now-t<=90.]
        if (len(points)<40 or points[-1][0]-points[0][0]<85.
                or any(not 0<b[0]-a[0]<=3. for a,b in zip(points,points[1:]))):return
        values=sorted(v for _,v in points)
        band=(values[len(values)//4],values[3*len(values)//4])
        temperatures=[]
        proxies=[]
        reference=model._log_saturation_pressure(state.get("progress_reference_temperature",model.environment_samples[-1][1]))
        for lag in (0.,10.,20.,30.,45.,60.):
            degrees=[];corrected=[];index=0
            for stamp,value in points:
                query=stamp-lag
                while index+1<len(model.environment_samples) and model.environment_samples[index+1][0]<=query:index+=1
                before,degree=model.environment_samples[index]
                if query<before:return
                if query!=before:
                    if index+1>=len(model.environment_samples):return
                    after,following=model.environment_samples[index+1]
                    if not 0<after-before<=3.:return
                    degree+=(following-degree)*(query-before)/(after-before)
                degrees.append(degree)
                corrected.append(value*math.exp(model._log_saturation_pressure(degree)-reference))
            temperatures.append(sum(degrees)/len(degrees))
            proxies.append(sum(corrected)/len(corrected))
        if "progress_band" not in state:
            state.update(progress_band=band,progress_temperatures=temperatures,
                         progress_proxies=proxies,progress_powered_s=state["powered_s"],
                         progress_reference_temperature=model.environment_samples[-1][1])
            return
        last_power=max([b for a,b,d,p,g in model.history if d<0 and p>0] or [now])
        spent=state["powered_s"]-state["progress_powered_s"]
        if (now-last_power<90. or spent<5. or band[1]>state["progress_band"][0]-.15
                or max(abs(a-b) for a,b in zip(temperatures,state["progress_temperatures"]))>.3
                or min(a-b for a,b in zip(state["progress_proxies"],proxies))<.15):return
        decline=state["progress_band"][0]-band[1]
        state.update(verified_powered_s=state["powered_s"],progress_band=band,
                     progress_temperatures=temperatures,progress_proxies=proxies,
                     progress_powered_s=state["powered_s"],raw_progress_at=now,attempts_without_progress=0)
        model.dry_feedback_evidence=dict(observed_at=now,response_at=now,pv=pv,
            temperature=model.environment_samples[-1][1],powered_s=spent,
            minimum_net_decline=decline,span_s=points[-1][0]-points[0][0],
            source="matched_condition_raw_progress",observed_motion_per_power_s=decline/spent,
            compensated_regulation=True,gain_identified=False)

    def minimum_on_s(self, direction):
        # Dose forecasting uses a real sampling/actuation quantum. It is not a
        # heater hold timer. Physical history still integrates reported output.
        if direction>0 and self.kind=="temperature":
            # A forecast quantum is not a mandatory heater ON interval.
            return 1.
        if direction>0 and self.kind=="humidity":
            return max(self._mist_quantum_s(),getattr(self,"humidity_pulse_s",1.))
        return self.tuning.min_dwell_s

    def _mist_quantum_s(self):
        quantum=getattr(self,"mist_host_quantum_s",1.)
        return (float(quantum) if not isinstance(quantum,bool)
                and isinstance(quantum,(int,float)) and math.isfinite(quantum)
                and .1<=quantum<=1. else 1.)

    def _mist_startup_grace_s(self):
        grace=getattr(self,"mist_host_startup_grace_s",5.)
        return (float(grace) if not isinstance(grace,bool)
                and isinstance(grace,(int,float)) and math.isfinite(grace)
                and 5.<=grace<=15. else 5.)

    def _mist_timed_capability(self):
        cap=getattr(self,'mist_host_timed_capability',None)
        if not isinstance(cap,dict) or cap.get('version')!='mist-bounded-v1':return None
        if any(isinstance(cap.get(k),bool) or not isinstance(cap.get(k),(int,float))
               or not math.isfinite(cap[k]) for k in ('max_s','observe_s','onset_reserve_s','off_reserve_s')):return None
        if not (1.<=cap['max_s']<=10. and .05<=cap['observe_s']<=.5
                and cap['onset_reserve_s']>=cap['observe_s'] and cap['off_reserve_s']>=0.):return None
        return cap

    def _mist_timing_context(self,mode='SHORT'):
        base=(self._mist_quantum_s(),self._mist_startup_grace_s())
        return base+('mist-bounded-v1',) if mode=='TIMED_LONG' and self._mist_timed_capability() else base

    def _mist_mode_for_dose(self,dose):
        if dose<1.:return 'SHORT'
        cap=self._mist_timed_capability()
        return 'TIMED_LONG' if cap and dose<=cap['max_s'] else 'NORMAL'

    def _mist_timed_reserve_s(self,include_onset=True):
        cap=self._mist_timed_capability()
        if cap is None:return self._mist_normal_reserve_s()
        context=self._mist_timing_context('TIMED_LONG')
        rows=[r for r in getattr(self,'mist_timed_off_samples',[]) if tuple(r.get('context',()))==context][-8:]
        onset=cap['onset_reserve_s'];off=cap['off_reserve_s']
        if len(rows)>=3:
            onset=max(r['startup_window_s'] for r in rows);off=max(r['overrun_s'] for r in rows)
        observed=getattr(self,'mist_observed_startup_window_s',None)
        if isinstance(observed,(int,float)) and not isinstance(observed,bool) and math.isfinite(observed):
            onset=max(onset,observed)
        return max(0.,off)+(max(0.,onset) if include_onset else 0.)

    def _record_mist_timed_long_timing(self,completed,receipt):
        cap=self._mist_timed_capability()
        if (cap is None or receipt.get('kind')!='mist_bounded_deadline_completion'
                or receipt.get('execution_mode')!='TIMED_LONG'
                or receipt.get('capability_version')!='mist-bounded-v1'):return False
        planned=completed['requested_s'];first=completed['first_positive_at'];off=completed['confirmed_off_at']
        dispatch=receipt.get('off_dispatch_at')
        if (not 1.<=planned<=cap['max_s'] or not isinstance(dispatch,(int,float)) or isinstance(dispatch,bool)
                or not math.isfinite(dispatch) or completed['enable_at']>first
                or dispatch+1e-9<first+planned or dispatch>off):return False
        window=completed.get('startup_window_s')
        if not isinstance(window,(int,float)) or isinstance(window,bool) or not math.isfinite(window) or window<0.:return False
        row=dict(confirmed_off_at=off,first_positive_at=first,requested_s=planned,
            overrun_s=max(0.,off-first-planned),startup_window_s=window,context=tuple(completed['context']),
            kind='confirmed_positive_timed_long_deadline')
        self.mist_timed_off_samples=sorted(getattr(self,'mist_timed_off_samples',[])+[row],
            key=lambda r:r['confirmed_off_at'])[-32:]
        return True

    def receive_mist_timing_receipt(self,receipt):
        """Consume deferred host data only; never replay an OFF or change input."""
        if not isinstance(receipt,dict) or not isinstance(receipt.get("context"),(tuple,list)):return False
        timed=receipt.get('kind')=='mist_bounded_deadline_completion'
        context=self._mist_timing_context('TIMED_LONG' if timed else 'SHORT')
        if timed and self._mist_timed_capability() is None:return False
        if tuple(receipt["context"])!=context:return False
        pending=getattr(self,"mist_completed_timing_requests",[])
        for index,completed in enumerate(pending):
            if tuple(completed["context"])!=context:continue
            keys=("enable_at","first_positive_at","requested_s","confirmed_off_at")
            if any(not isinstance(receipt.get(key),(int,float)) or isinstance(receipt.get(key),bool)
                   or not math.isfinite(receipt[key]) or abs(receipt[key]-completed[key])>1e-8 for key in keys):continue
            accepted=(self._record_mist_timed_long_timing(completed,receipt) if timed else
                self._record_mist_short_timing(completed["confirmed_off_at"],completed["requested_s"],
                completed["first_positive_at"],context,enable_at=completed["enable_at"],receipt=receipt))
            if accepted:
                self.mist_completed_timing_requests=pending[:index]+pending[index+1:]
                for record in getattr(self.response_model,"mist_request_execution_records",[]):
                    if record["enabled_at"]==completed["enable_at"] and record["off_at"]==completed["confirmed_off_at"]:
                        record.update(complete=True,completion_provenance=('verified_TIMED_LONG_deadline_receipt' if timed else 'verified_SHORT_deadline_receipt'),
                            executed_request_s=record["planned_s"],timing_bound_s=max(0.,record["observed_span_s"]
                                +record.get('possible_onset_upper_s',0.)-record["planned_s"]))
            return bool(accepted)
        return False

    @staticmethod
    def _mist_short_witness(receipt,enable_at,planned,dispatch,now):
        """Native window before first MV>0 and OFF latency. Anything invalid is no witness."""
        native=receipt.get("coordinator_first_positive_at");last_zero=receipt.get("last_nonpositive_at")
        deadline=receipt.get("deadline_at");earliest=receipt.get("registered_at",enable_at)
        valid=(all(isinstance(v,(int,float)) and not isinstance(v,bool) and math.isfinite(v)
                   for v in (native,last_zero,deadline,earliest))
               and earliest<=enable_at and earliest<=last_zero<=native
               and abs(deadline-native-planned)<=1e-6 and dispatch+1e-9>=deadline)
        return dict(enable_at=enable_at,onset_start_at=last_zero if valid else None,
                    onset_window_s=native-last_zero if valid else None,
                    onset_end_at=native if valid else None,
                    off_latency_s=max(0.,now-native-planned) if valid else None)

    def _record_mist_short_timing(self,now,planned,first_positive,context,*,enable_at=None,receipt=None):
        # Confirmation time alone cannot distinguish early cancellation plus
        # slow OFF from a completed deadline. Older hosts supply no receipt.
        if (not isinstance(receipt,dict) or receipt.get("kind")!="mist_deadline_completion"
                or not isinstance(receipt.get("context"),(tuple,list))
                or tuple(receipt["context"])!=context):return False
        for key,expected in (("enable_at",enable_at),("first_positive_at",first_positive),
                             ("requested_s",planned),("confirmed_off_at",now)):
            actual=receipt.get(key)
            if (not all(isinstance(v,(int,float)) and not isinstance(v,bool) and math.isfinite(v)
                        for v in (actual,expected)) or abs(actual-expected)>1e-8):return False
        dispatch=receipt.get("off_dispatch_at")
        if (not isinstance(dispatch,(int,float)) or isinstance(dispatch,bool) or not math.isfinite(dispatch)
                or enable_at>first_positive or dispatch+1e-9<first_positive+planned or dispatch>now):return False
        # Permission-only/aborted attempts cannot calibrate a zero overrun.
        if (not isinstance(context,tuple) or len(context)!=2 or context[0]>=1.
                or not all(isinstance(v,(int,float)) and not isinstance(v,bool) and math.isfinite(v)
                           for v in (now,planned,first_positive))
                or not 0.<planned<1. or now-first_positive+1e-9<planned):return False
        sample=dict(confirmed_off_at=now,first_positive_at=first_positive,requested_s=planned,
                    overrun_s=max(0.,now-first_positive-planned),context=context,
                    kind="confirmed_positive_short_deadline")
        sample.update(self._mist_short_witness(receipt,enable_at,planned,dispatch,now))
        self._mist_capture_short_witness(sample,receipt)
        if sample['onset_start_at'] is not None:
            for row in getattr(self.response_model,'mist_normal_onset_uncertainty',[]):
                if row['enabled_at']==enable_at:row['seconds_upper']=max(0.,first_positive-sample['onset_start_at'])
        self.mist_typed_off_samples=sorted(getattr(self,"mist_typed_off_samples",[])+[sample],
            key=lambda row:row["confirmed_off_at"])[-32:]
        self._mist_sync_short_onsets(now)
        return True

    def _mist_short_witness_references(self):
        m=self.response_model;references=set()
        def add(r,generation,context,requested):
            if isinstance(generation,int) and not isinstance(generation,bool):
                references.add((generation,tuple(context),r.get('enabled_at'),r.get('off_at'),requested))
        for r in getattr(m,'mist_request_execution_records',[]):
            if r.get('mode')=='SHORT':add(r,r.get('generation'),r.get('context',()),r.get('planned_s'))
        fits=[m.fits.get(1)]+[f for (g,d),f in m.models.items() if d==1]+list(getattr(m,'mist_response_candidates',[]))
        for fit in fits:
            if not isinstance(fit,dict):continue
            proof=fit.get('mist_waveform_proof',{});execution=fit.get('mist_execution_proof',{})
            for r in proof.get('requests',[]):
                if isinstance(r,dict):add(r,proof.get('generation'),self._mist_timing_context('SHORT'),r.get('requested_s'))
            for r in execution.get('requests',[]):
                if r.get('mode')=='SHORT':add(r,r.get('generation'),r.get('context',()),r.get('planned_s'))
        return references

    def _mist_prune_short_witnesses(self):
        references=self._mist_short_witness_references()
        # Hard RAM bound; overflow only loses discount eligibility, never proof
        # or costs. 4096 covers sixteen full 256-request execution references.
        evidence=[r for r in getattr(self,'mist_short_witness_evidence',()) if r[:5] in references]
        self.mist_short_witness_evidence=tuple(sorted(evidence,key=lambda r:(r[3],r[2]))[-4096:])

    def _mist_capture_short_witness(self,sample,receipt):
        if sample.get('onset_start_at') is None:return
        matches=[r for r in getattr(self.response_model,'mist_request_execution_records',[])
            if r.get('mode')=='SHORT' and tuple(r.get('context',()))==tuple(sample['context'])
                and r.get('enabled_at')==sample['enable_at'] and r.get('off_at')==sample['confirmed_off_at']
                and r.get('first_positive_at')==sample['first_positive_at'] and r.get('planned_s')==sample['requested_s']]
        if len(matches)!=1:return
        generation=matches[0].get('generation')
        if not isinstance(generation,int) or isinstance(generation,bool):return
        sample['generation']=generation
        row=(generation,tuple(sample['context']),sample['enable_at'],sample['confirmed_off_at'],sample['requested_s'],
            sample['first_positive_at'],sample['onset_start_at'],sample['onset_end_at'],sample['onset_window_s'],
            sample['off_latency_s'],receipt.get('registered_at',sample['enable_at']),receipt['deadline_at'],receipt['off_dispatch_at'])
        evidence=getattr(self,'mist_short_witness_evidence',())
        previous=[r for r in evidence if r[:5]==row[:5]]
        if previous:
            if previous[0]!=row:return  # A receipt cannot revise immutable evidence.
        else:self.mist_short_witness_evidence=evidence+(row,)
        self._mist_prune_short_witnesses()

    def _mist_short_proof_witness_samples(self):
        # Read-only projection. These old records NEVER enter the last8 forecast.
        return [dict(generation=r[0],context=r[1],enable_at=r[2],confirmed_off_at=r[3],requested_s=r[4],
            first_positive_at=r[5],onset_start_at=r[6],onset_end_at=r[7],onset_window_s=r[8],off_latency_s=r[9],
            registered_at=r[10],deadline_at=r[11],off_dispatch_at=r[12],kind='confirmed_positive_short_deadline')
            for r in getattr(self,'mist_short_witness_evidence',())]

    def _mist_snapshot_witness_compatible(self,snapshot,memo=None):
        if snapshot is None:return True  # Generic price does not use a fitted kernel.
        m=self.response_model;identity=tuple(snapshot.get('fit_identity',()))
        if memo is not None and identity in memo:return memo[identity]
        fits=[m.fits.get(1)]+[f for (g,d),f in m.models.items() if d==1]+list(getattr(m,'mist_response_candidates',[]))
        result=any(isinstance(f,dict) and m._mist_fit_identity(f)==identity
            and not m._fit_untrusted(f) and self._mist_short_witness_compatible(f) for f in fits)
        if memo is not None:memo[identity]=result
        return result

    def _mist_latency_margin(self):
        quantum=self._mist_quantum_s()
        context=(quantum,self._mist_startup_grace_s())
        typed=[row["overrun_s"] for row in getattr(self,"mist_typed_off_samples",[])
               if row.get("kind")=="confirmed_positive_short_deadline" and tuple(row.get("context",()))==context][-8:]
        if quantum<1. and len(typed)>=3:
            return max(typed)  # Recent successful typed upper, never latest-only.
        # Retained legacy scalar may mix exposure inference and measured delay.
        # Preserve it as fallback, not as an irrevocable typed observation.
        inferred=getattr(self,"mist_inferred_off_delay_s",None)
        if quantum<1. and inferred is None:
            inferred=getattr(self,"mist_short_off_delay_s",None)
            if inferred is None:
                completed=[b-a for a,b,d,p,g in self.response_model.history
                    if d==1 and p>0 and quantum<=b-a<1.
                    and self.last_transition is not None and b<=self.last_transition]
                if completed:inferred=max(0.,max(completed)-quantum)
            if inferred is not None:self.mist_inferred_off_delay_s=max(0.,inferred)
        if quantum<1. and inferred is not None:return max(0.,inferred)
        return max(0.,getattr(self,"mist_off_delay_s",0.))


    def _record_mist_execution(self,now,enable,first,planned,context,power):
        if first is None or enable is None or context is None:return
        mode=('TIMED_LONG' if context and len(context)==3 and context[-1]=='mist-bounded-v1'
              else 'SHORT' if planned<1. else 'NORMAL')
        decision=self.last_time
        complete=bool(mode=="NORMAL" and decision is not None and decision>=first
                      and 0.<=now-decision<=3.
                      and self.diagnostics.get("requested_direction")==0
                      and self.diagnostics.get("reason") in ("duty","pulse_off","passive_settle",
                          "coast_to_target","mist_coast_to_target","mist_dose_complete","predicted_dose_limit"))
        requested=max(0.,decision-first) if complete else planned
        onset=0.
        if mode in ("NORMAL","TIMED_LONG"):
            rows=[r for r in getattr(self.response_model,"mist_normal_onset_uncertainty",[]) if r["enabled_at"]==enable]
            if rows:onset=rows[-1]['seconds_upper']
            elif mode=='TIMED_LONG':
                measured=getattr(self,'mist_observed_startup_window_s',None)
                onset=(max(0.,measured) if isinstance(measured,(int,float)) and not isinstance(measured,bool) and math.isfinite(measured)
                       else max(0.,first-enable))
            else:onset=min(max(0.,first-enable),max(1.,getattr(self,'mist_normal_feedback_gap_s',1.)))
        timing=(max(0.,now-first+onset-requested)
                if mode in ("NORMAL","TIMED_LONG") else max(0.,now-first-planned))
        record=dict(enabled_at=enable,off_at=now,generation=self.response_model.generation,
            planned_s=planned,initial_hint_s=planned,executed_request_s=requested,mode=mode,context=tuple(context),
            first_positive_at=first,observed_positive_s=power,observed_span_s=now-first,
            possible_onset_upper_s=onset,timing_bound_s=timing,complete=complete,
            completion_provenance="ordinary_feedback_OFF_after_request" if complete else "unconfirmed_or_early_OFF")
        rows=getattr(self.response_model,"mist_request_execution_records",[])
        self.response_model.mist_request_execution_records=[r for r in rows if now-r["off_at"]<=900.]+[record]
        self._record_mist_far_onset(enable,first)

    def _record_mist_far_onset(self,enable,first):
        self._mist_sync_short_onsets(first)

    def _mist_sync_short_onsets(self,now):
        """Pay unobserved SHORT power once; never fabricate observed input or proof."""
        if self.kind!='humidity':return
        m=self.response_model
        records=list(getattr(m,'mist_request_execution_records',[]))
        recorded={(r.get('enabled_at'),r.get('generation')) for r in records}
        # Older hot sources retained request tuples without execution metadata.
        # They still owe possible onset; this accounting row grants no completion.
        for enable,off,planned,powered,generation in getattr(m,'mist_request_records',[]):
            if 0.<planned<1. and (enable,generation) not in recorded:
                records.append(dict(enabled_at=enable,off_at=off,planned_s=planned,
                    generation=generation,mode='SHORT',first_positive_at=None))
        first=getattr(self,'mist_power_started_at',None)
        enabled=self.last_transition
        if (self.direction>0 and first is not None and enabled is not None
                and (getattr(self,'mist_active_execution_mode',None)=='SHORT'
                    or 0.<(getattr(self,'mist_active_dose_s',None) or 0.)<1.)):
            records.append(dict(enabled_at=enabled,first_positive_at=first,off_at=now,
                generation=m.generation,mode='SHORT',planned_s=getattr(self,'mist_active_dose_s',None),
                context=self._mist_timing_context('SHORT')))
        old=getattr(m,'mist_normal_onset_uncertainty',[])
        prices=getattr(m,'mist_short_onset_prices',{})
        normal=[r for r in old if r.get('kind') not in (
            'unobserved_far_short_onset_bound_not_actual_energy','unobserved_short_onset_bound_not_actual_energy')]
        self._mist_prune_short_witnesses()
        witnesses=getattr(self,'mist_typed_off_samples',[])+self._mist_short_proof_witness_samples()
        result=[];seen=set();snapshot_witness_memo={}
        for r in records:
            enable=r.get('enabled_at');first=r.get('first_positive_at');off=r.get('off_at')
            if first is None:
                starts=[a for a,b,d,p,g in m.history if d==1 and p>0. and g==r.get('generation')
                    and enable is not None and a>=enable and off is not None and a<off]
                first=min(starts) if starts else None
            if (r.get('mode')!='SHORT' or first is None or off is None or now-off>900.
                    or (enable,r.get('generation')) in seen):continue
            seen.add((enable,r.get('generation')))
            context=tuple(r.get('context',()))
            snapshots=[x for x in getattr(m,'mist_commitments',[]) if x['enabled_at']==enable
                and x['generation']==r.get('generation')]
            snap=snapshots[-1] if snapshots else None
            matches=[w for w in witnesses if w.get('enable_at')==enable
                and w.get('requested_s')==r.get('planned_s') and tuple(w.get('context',()))==context
                and w.get('generation',r.get('generation'))==r.get('generation')
                and w.get('confirmed_off_at')==off and w.get('first_positive_at')==r.get('first_positive_at')
                and all(isinstance(w.get(k),(int,float)) and not isinstance(w.get(k),bool)
                    and math.isfinite(w[k]) for k in ('onset_start_at','onset_window_s'))
                and w['onset_window_s']>=0. and w['onset_start_at']+w['onset_window_s']<=off]
            # History may start before the legacy pre-FE controller stamp. A
            # real native witness wins; absent one, keep the declared positive bound.
            actual=[(a,b,p) for a,b,d,p,g in m.history if d==1 and p>0. and g==r.get('generation')
                and a>=enable and a<off and b>enable]
            if matches and self._mist_snapshot_witness_compatible(snap,snapshot_witness_memo):
                witness=matches[-1];left=witness['onset_start_at']
                right=left+witness['onset_window_s']
            else:
                right=min([first]+[a for a,b,p in actual]);left=right-self._mist_short_declared_onset()
            if right<=left:continue
            # Exact fractional set difference, including earlier NORMAL rows.
            covers=actual+[(x['first_positive_at']-x['seconds_upper'],x['first_positive_at'],x.get('fraction',1.))
                for x in normal if x.get('enabled_at')==enable]
            points=sorted({left,right}|{max(left,min(right,t)) for a,b,p in covers for t in (a,b)})
            pieces=[]
            for a,b in zip(points,points[1:]):
                p=max(0.,1.-max([0.]+[p for x,y,p in covers if x<=a and b<=y]))
                if b>a and p>0.:pieces.append((a,b,p))
            possible=sum((b-a)*p for a,b,p in pieces)
            # One own-L shared by possible onset and observed positive input.
            if snap:snap['onset_reserved_s']=possible
            supported=(snap['input_limit_s'] if snap and not snap.get('unfulfilled_kernel_refuted_at')
                and snap.get('validated_policy_s',snap['requested_s'])>=snap['qualified_request_s'] else 0.)
            archived=m.models.get((r.get('generation'),1)) if r.get('generation')!=m.generation else None
            generic=max(m.mist_uncertain_gain_upper(m.fits.get(1)),m.mist_uncertain_gain_upper(archived))
            service=getattr(m,'mist_feedback_service',None)
            if isinstance(service,dict):
                generic=max([generic]+[x['upper_gain'] for x in service.get('records',[])
                    if x.get('enabled_at')==enable])
            bridge=getattr(m,'mist_context_bridge',None)
            if isinstance(bridge,dict) and any(x.get('enabled_at')==enable for x in bridge.get('requests',[])):
                generic=max(generic,bridge['upper_gain'])
            key=(enable,r.get('generation'))
            generic=max([generic,prices.get(key,0.),snap['gain_upper'] if snap else 0.]+[
                x.get('unknown_gain_upper',x.get('gain_upper',0.)) for x in old
                if x.get('enabled_at')==enable and x.get('kind') in (
                    'unobserved_far_short_onset_bound_not_actual_energy','unobserved_short_onset_bound_not_actual_energy')])
            prices[key]=generic
            for a,b,p in pieces:
                take=min((b-a)*p,supported);supported-=take
                result.append(dict(enabled_at=enable,generation=r.get('generation'),first_positive_at=b,
                    seconds_upper=b-a,fraction=p,supported_seconds=take,gain_upper=snap['gain_upper'] if snap else generic,
                    unknown_gain_upper=generic,delay_s=snap['delay_s'] if snap else 90.,tau_s=snap['tau_s'] if snap else 90.,
                    kind='unobserved_short_onset_bound_not_actual_energy'))
        orphaned=[r for r in old if r.get('kind') in (
            'unobserved_far_short_onset_bound_not_actual_energy','unobserved_short_onset_bound_not_actual_energy')
            and not any(enable==r.get('enabled_at') for enable,g in seen)
            and now-r['first_positive_at']<=900.]
        m.mist_normal_onset_uncertainty=normal+orphaned+result
        m.mist_short_onset_prices={key:value for key,value in prices.items() if key in seen}

    def _mist_short_possible_seconds(self,now,enabled=None):
        self._mist_sync_short_onsets(now)
        return sum(max(0.,min(now,r['first_positive_at'])-max(now-900.,r['first_positive_at']-r['seconds_upper']))
            *r.get('fraction',1.) for r in getattr(self.response_model,'mist_normal_onset_uncertainty',[])
            if r.get('kind')=='unobserved_short_onset_bound_not_actual_energy'
                and (enabled is None or r['enabled_at']==enabled))

    def _mist_short_quota_usage(self,now,recent):
        self._mist_sync_short_onsets(now)
        possible={}
        for r in getattr(self.response_model,'mist_normal_onset_uncertainty',[]):
            value=max(0.,min(now,r['first_positive_at'])-max(now-900.,r['first_positive_at']-r['seconds_upper']))*r.get('fraction',1.)
            possible[r['enabled_at']]=possible.get(r['enabled_at'],0.)+value
        actual=sum(max(0.,min(b,now)-max(a,now-900.))*p for a,b,d,p,g in self.response_model.history if d==1 and p>0.)
        reserved=sum(max(0.,r['exposure']-r.get('actual_s',0.)-possible.get(r.get('enabled_at'),0.))
            for r in recent if r.get('off_at') is None and not r.get('closed'))
        return actual+sum(possible.values()),reserved

    def _record_mist_normal_onset(self):
        if self.kind!="humidity":return
        plan=getattr(self,"mist_active_dose_s",None);first=getattr(self,"mist_power_started_at",None)
        if plan is None or plan<1. or first is None or self.last_transition is None:return
        model=self.response_model;rows=getattr(model,"mist_normal_onset_uncertainty",[])
        if any(row["enabled_at"]==self.last_transition for row in rows):return
        snapshots=[row for row in getattr(model,"mist_commitments",[]) if row["enabled_at"]==self.last_transition]
        snapshot=snapshots[-1] if snapshots else None
        if getattr(self,'mist_active_execution_mode',None)=='TIMED_LONG':
            actual=getattr(self,'mist_observed_startup_window_s',None)
            gap=(max(0.,actual) if isinstance(actual,(int,float)) and not isinstance(actual,bool) and math.isfinite(actual)
                 else max(0.,first-self.last_transition))
        else:gap=min(max(0.,first-self.last_transition),max(1.,getattr(self,"mist_normal_feedback_gap_s",1.)))
        supported=min(gap,snapshot["input_limit_s"]) if snapshot else 0.
        if snapshot:snapshot["onset_reserved_s"]=gap
        rows.append(dict(enabled_at=self.last_transition,first_positive_at=first,
            seconds_upper=gap,supported_seconds=supported,
            gain_upper=snapshot["gain_upper"] if snapshot else 8.,
            delay_s=snapshot["delay_s"] if snapshot else 90.,tau_s=snapshot["tau_s"] if snapshot else 90.,
            kind="unobserved_normal_onset_bound_not_actual_energy"))
        model.mist_normal_onset_uncertainty=[row for row in rows if first-row["first_positive_at"]<=900.]

    def _mist_normal_reserve_s(self):
        # NORMAL doses have neither the subsecond deadline nor its receipt.
        # One possible first-MV observation interval plus one next wake/OFF.
        gap=max(1.,getattr(self,"mist_normal_feedback_gap_s",1.))
        return 2.*gap+max(0.,getattr(self,"mist_off_delay_s",0.))

    def _mist_mode_dose(self,exposure):
        short=max(0.,min(.999,exposure-self._mist_short_full_reserve())) if self._mist_quantum_s()<1. else 0.
        normal=max(0.,exposure-self._mist_normal_reserve_s())
        cap=self._mist_timed_capability()
        if cap:
            timed=max(0.,min(cap['max_s'],exposure-self._mist_timed_reserve_s()))
            if timed>=1. and (normal<=cap['max_s'] or normal<1.):return timed
        return normal if normal>=1. else short

    def _unknown_mist_dose(self,now,pv,target,fit=None,predicted=None):
        self._mist_sync_short_onsets(now)
        self.mist_unknown_blocked=False
        self.mist_resource_exhausted=False
        pending=(self.response_model.mist_admission_cost(self.response_model.mist_admission_envelope(now,fit),fit,0.,0.)
                 if fit is not None and self.response_model._mist_current_net_proof(now,fit) is not None
                 else self.response_model.mist_upper_pending(now,fit))
        base=pv;uncertainty=.25
        if fit is not None:uncertainty=max(.25,2.*fit.get("rmse",0.),2.*fit.get("validation_rmse",0.))
        upper_gain=self.response_model.mist_uncertain_gain_upper(fit)
        # Never round a dose up to a quantum that cannot fit current headroom.
        exposure=(target+self.tuning.overshoot_limit-base-pending-uncertainty)/upper_gain
        active_start=getattr(self,"mist_power_started_at",None)
        active_plan=getattr(self,"mist_active_dose_s",None)
        active=bool(self.direction>0 and active_start is not None and active_plan is not None)
        if active:
            margin=(self._mist_timed_reserve_s(False) if getattr(self,'mist_active_execution_mode',None)=='TIMED_LONG' else
                    self._mist_short_full_reserve(False) if active_plan<1. else
                    max(1.,getattr(self,"mist_normal_feedback_gap_s",1.))+max(0.,getattr(self,"mist_off_delay_s",0.)))
            available=exposure-margin
        else:available=self._mist_mode_dose(exposure)
        pilot=self.response_model.pilot
        unconfirmed=fit is None or fit.get("reference_transfer")
        if unconfirmed and (pilot is not None and pilot["direction"]>0
                            or getattr(self.response_model,"mist_acquisition_epoch",None) is not None):
            used,attempts=self.response_model.mist_acquisition_usage()
            remaining=(0. if self.response_model.mist_acquisition_closed_without_predictor()
                       else max(0.,MIST_UNKNOWN_ON_BUDGET_S-used))
            resource_available=(remaining-margin if active else self._mist_mode_dose(remaining))
            available=min(available,resource_available)
            limit=math.ceil(MIST_UNKNOWN_ON_BUDGET_S/self._mist_quantum_s())
            self.mist_resource_exhausted=remaining<self._mist_quantum_s()+self._mist_short_full_reserve(not active) or attempts>=limit
            if attempts>=limit:available=0.
        verification_remaining,verification_attempts_exhausted=self.response_model.mist_verification_remaining()
        verification_available=(verification_remaining-margin if active else self._mist_mode_dose(verification_remaining))
        available=min(available,verification_available)
        if verification_attempts_exhausted:available=0.
        if verification_remaining<self._mist_quantum_s()+self._mist_short_full_reserve(not active) or verification_attempts_exhausted:
            self.mist_resource_exhausted=True
        # Coalesce an already warranted provisional correction rather than
        # spending its finite resource on repeatedly sub-observable fragments.
        # This never adds water: the same raw upper envelope must admit the
        # whole batch, and incompatible near-goal batches use normal feedback.
        if (not active and target-pv>3. and fit is not None and not fit.get("reference_transfer")
                and not self.response_model.mist_prediction_confident(fit)
                and fit.get("gain",0.)>0.):
            signal=max(.1,3.*fit.get("rmse",0.),3.*fit.get("validation_rmse",0.))
            batch=max(self._mist_quantum_s(),signal/fit["gain"])
            empty_headroom=self._mist_mode_dose((target+self.tuning.overshoot_limit-base-uncertainty)/upper_gain)
            if self._mist_quantum_s()<1. and empty_headroom<1.:batch=min(batch,.999)
            if (batch>self._mist_quantum_s() and batch<=empty_headroom
                    and batch<=verification_remaining-self._mist_short_full_reserve(not active)
                    and available<batch):
                available=0.
        if active:
            # Pending/cost already includes this dose's observed input. The
            # allocator returns TOTAL duration to the active timer, so convert
            # the remaining safe future allowance without extending admission.
            elapsed=max(0.,now-active_start)
            return min(active_plan,max(0.,elapsed+available))
        self.mist_unknown_blocked=available<self._mist_quantum_s()
        if self._mist_quantum_s()<1. and target-pv<=3.:
            return self._mist_quantum_s() if not self.mist_unknown_blocked else 0.
        return max(0.,min(MIST_UNKNOWN_ON_BUDGET_S,available))


    def _mist_bridge_active(self):
        bridge=getattr(self.response_model,'mist_context_bridge',None)
        if not isinstance(bridge,dict) or bridge.get('refuted') or bridge['generation']!=self.response_model.generation:return False
        requests=bridge.get('requests',[])
        return bool(getattr(self,'mist_active_bridge_enabled',False)
            and requests and requests[-1].get('enabled_at')==self.last_transition
            and requests[-1].get('off_at') is None and self.direction==1
            and getattr(self,'mist_active_execution_mode',None)=='SHORT'
            and getattr(self,'mist_active_dose_s',None)==requests[-1]['dose_s'])

    def _mist_service_active(self):
        s=getattr(self.response_model,'mist_feedback_service',None)
        return bool(getattr(self,'mist_active_service_enabled',False) and isinstance(s,dict) and s['records']
            and s['records'][-1].get('enabled_at')==self.last_transition and self.direction==1
            and s['records'][-1].get('off_at') is None
            and self.mist_active_dose_s==s['records'][-1]['dose_s'])

    def _mist_service_plan_matches(self,now,pv,target):
        p=getattr(self,'mist_admission_plan',None)
        return bool(p and p.get('raw_service') and p['at']==now and p['pv']==pv and p['target']==target
            and p['generation']==self.response_model.generation and p['dose_s']==self.minimum_on_s(1)
            and tuple(p['context'])==self._mist_timing_context(p['mode'])
            and p['mode']==getattr(self,'mist_requested_execution_mode',None))

    def _mist_raw_service_dose(self,now,pv,target,active,*,warranted=False,mode='hold'):
        self._mist_sync_short_onsets(now)
        self.mist_service_candidate=None
        m=self.response_model;s=getattr(m,'mist_feedback_service',None)
        if (self.kind!='humidity' or mode!='hold' or not warranted or not isinstance(s,dict)
                or m.mist_prediction_confident(m.fits.get(1)) or self.diagnostics.get('feedback_basis')!='pair_mean'
                or not m.compensation_ready(now) or self._mist_timed_capability() is None
                or getattr(self,'mist_failed_power_attempts',0)>=8):return None
        if not any(r.get('complete') and r.get('observed_span_s',0.)>0.
                and abs(r.get('observed_positive_s',0.)-r['observed_span_s'])<=1e-7
                and r.get('completion_provenance') in ('verified_SHORT_deadline_receipt','verified_TIMED_LONG_deadline_receipt')
                for r in getattr(m,'mist_request_execution_records',[])):return None
        if active:
            if not self._mist_service_active():return None
            r=s['records'][-1]
            self.mist_current_fit=True;self.mist_continue_allowed=False
            self.mist_selected_execution_mode=r['mode']
            self.mist_headroom_blocked=False;self.mist_unknown_blocked=False
            self.mist_admission_plan=dict(at=now,pv=pv,target=target,generation=m.generation,
                dose_s=r['dose_s'],context=r['context'],mode=r['mode'],raw_service=True,
                cost=r['cost'],uncertainty=0.,allowed_upper=r['allowed_upper'])
            return r['dose_s']  # Immutable native deadline, never extended.
        if pv>=target-.1:return None
        if len(s['buffer'])<8 or now-s['buffer'][0][0]<30. or now-s['buffer'][-1][0]>3.:return None
        holding,far_dose=self._mist_far_lane_dose(now,pv,target)
        if holding:return far_dose
        unresolved=[r for r in s['records'] if not r.get('closed') and not r.get('observation_ready')]
        if unresolved:return None
        candidate=s.get('candidate')
        if candidate and now<=candidate['frozen_at']:return None  # Strict future declaration; no permission consumed.
        context=self._mist_timing_context('SHORT');quantum=context[0]
        if quantum>=1.:return None
        temperature=m.environment_samples[-1][1]
        anchor=s.get('context_anchor')
        if anchor is None:s['context_anchor']=(temperature,pv)
        elif abs(temperature-anchor[0])>1. or abs(pv-anchor[1])>10.:
            s['context_anchor']=(temperature,pv)
            if s.get('candidate'):
                s['past_candidates']=(s.get('past_candidates',[])+[s['candidate']])[-8:]
            s['training']=[];s['validation']=[];s['candidate']=None;s['envelope']=None
            s['candidate_failed']=False
        entry=False
        if s['inhibited']:
            hardware_success=bool(s['witnesses'] or any(isinstance(f,dict) and f.get('mist_prediction_proof',{}).get('available') for f in m.models.values()))
            previous=s.get('inhibited_context',s['context_anchor'])
            entry=bool(hardware_success and (abs(temperature-previous[0])>2. or abs(pv-previous[1])>10.)
                and all(abs(temperature-t)>2. or abs(pv-h)>10. for t,h in s.get('entry_contexts',[])))
            if not entry:return None
        envelope=s.get('envelope')
        qualified=bool(envelope and not s.get('candidate_failed') and tuple(envelope['context'])==context
            and max(0.,envelope['temperature_range'][0]-temperature,temperature-envelope['temperature_range'][1])<=1.
            and max(0.,envelope['pv_range'][0]-pv,pv-envelope['pv_range'][1])<=10.)
        recent=[r for r in s['records'] if 0.<=now-r['reserved_at']<=900.]
        if not qualified and sum(not r.get('envelope') and not r.get('far_lane') for r in recent)>=6:return None
        actual,reserved=self._mist_short_quota_usage(now,recent)
        unknown,known=m._mist_pending_envelopes(now,m.fits.get(1));old_upper=unknown+m._mist_known_remaining(now,known)
        rise=max(0.,m.local_rate(now,30.) or 0.)*90.
        upper=max(16.,m.mist_uncertain_gain_upper(m.fits.get(1)))
        pool,ids=m._service_pool(now)
        incoming_pool,_=m._service_pool(now,include_margin=False)
        attribution={};m._mist_pending_envelopes(now,m.fits.get(1),unvalidated_requests=attribution)
        service_starts={r.get('enabled_at') for r in s['records'] if r.get('enabled_at') is not None}
        incoming_uncovered=sum(v for (enabled,g),v in attribution.items() if enabled in service_starts)
        incoming=incoming_pool+incoming_uncovered
        candidates=[]
        # Small corrections are ordinary conservative feedback, not compulsory
        # identification output. A clearly adverse load may warrant more ON.
        def clean_current_min(r):
            physical=r.get('physical_context');first=r.get('first_positive_at')
            samples=[x for x in r.get('samples',[]) if first is not None and first-60.<=x[0]<=first+270.]
            return bool(r.get('closed') and r.get('whole') and r.get('verified') and r.get('full_mv')
                and r.get('response_variant_count')==7 and r.get('dose_s')==quantum and r.get('actual_s',0.)>0.
                and tuple(r.get('context',()))==context and physical is not None
                and abs(physical[0]-s['context_anchor'][0])<=1. and abs(physical[1]-s['context_anchor'][1])<=10.
                and samples and all(x[3] for x in samples)
                and max(abs(x[2]-temperature) for x in samples)<=1.)
        clean_min=[r for r in s['records'] if clean_current_min(r)]
        recent_min=clean_min[-2:]
        adverse=bool(len(recent_min)==2 and all(r.get('classification') in ('failed','inconclusive') for r in recent_min) and target-pv>5.)
        # Opportunity is not prediction success: the real local TRAIN pair
        # and two predeclared fresh whole responses must all still exist.
        by_id={r['reserved_at']:r for r in clean_min}
        current_hypothesis=s.get('candidate')
        training_ids=[item.get('record_id') for item in s['training']]
        hypotheses=([current_hypothesis] if isinstance(current_hypothesis,dict) and len(training_ids)==2
            and set(training_ids)==set(current_hypothesis.get('training_ids',[])) else [])
        opportunity=False
        for hypothesis in hypotheses:
            if (hypothesis.get('timing_policy')!='paid-timing-v1'
                    or tuple(hypothesis.get('context',()))!=context):continue
            ids=hypothesis.get('training_ids',[]);frozen=hypothesis.get('frozen_at')
            if (len(ids)!=2 or len(set(ids))!=2 or any(i not in by_id for i in ids)
                    or not isinstance(frozen,(int,float)) or frozen>now
                    or any(by_id[i]['first_positive_at']+270.>frozen+1e-9 for i in ids)):continue
            future=[]
            for record in clean_min:
                coverage=record.get('timing_excess_coverage')
                if (isinstance(coverage,dict) and record['reserved_at']>frozen
                        and coverage.get('frozen_at')==frozen
                        and coverage.get('reference_span')==hypothesis.get('actual_span')
                        and coverage.get('reserved_exposure')==record.get('exposure')
                        and tuple(coverage.get('context',()))==context):future.append(record['reserved_at'])
            if len(set(future))>=2:opportunity=True;break
        adverse=adverse or bool(opportunity and target-pv>5.)
        # ONE fully generic larger correction, then another NEW clean MIN.
        if adverse and any(r.get('actual_s',0.)>0. and r.get('dose_s',0.)>quantum
                and r['reserved_at']>recent_min[-1]['reserved_at'] for r in s['records']):adverse=False
        modes=['SHORT']+(['TIMED_LONG'] if adverse else [])
        for execution_mode in modes:
            reserve=self._mist_short_full_reserve() if execution_mode=='SHORT' else self._mist_timed_reserve_s(True)
            minimum=quantum if execution_mode=='SHORT' else 1.
            maximum=(.999 if adverse else quantum) if execution_mode=='SHORT' else self._mist_timed_capability()['max_s']
            if minimum>maximum:continue
            margin=1.;allowed_upper=self.tuning.overshoot_limit
            def price(dose):return old_upper+upper*(dose+reserve)+margin+rise
            dose=minimum;cost=price(dose)
            used_envelope=False;extra=0.
            if qualified and execution_mode=='SHORT' and dose==quantum:
                margin=envelope['margin'];allowed_upper=2.5
                extra=max(0.,incoming_pool-envelope['incoming'])
                timing_extra=upper*max(0.,dose+reserve-envelope['actual_span'])
                cost=max(0.,old_upper-pool)+max(pool,envelope['peak']+extra+margin)+rise+timing_extra
                used_envelope=True
            if cost>target+allowed_upper-pv:continue
            if adverse and not used_envelope:
                lo,hi=minimum,maximum
                for i in range(16):
                    mid=(lo+hi)/2.
                    if price(mid)<=target+self.tuning.overshoot_limit-pv and actual+reserved+mid+reserve<=12.:lo=mid
                    else:hi=mid
                dose=lo;cost=price(dose)
            if actual+reserved+dose+reserve>12.:continue
            candidates.append(dict(dose=dose,mode=execution_mode,reserve=reserve,exposure=dose+reserve,
                context=self._mist_timing_context(execution_mode),cost=cost,upper_gain=upper,
                allowed_upper=allowed_upper,envelope=(dict(envelope) if used_envelope else None),
                pool_extra=extra,pool_ids=list(ids),old_upper=max(0.,old_upper-pool),incoming=incoming,
                context_entry=entry,physical_context=(temperature,pv),incoming_uncovered=incoming_uncovered))
        if not candidates:return None
        selected=max(candidates,key=lambda x:x['dose']) if adverse else candidates[0]
        self.mist_service_candidate=selected;self.mist_current_fit=True;self.mist_continue_allowed=False
        self.mist_headroom_blocked=False;self.mist_unknown_blocked=False
        self.mist_selected_predictor=None;self.mist_selected_execution_mode=selected['mode']
        self.mist_admission_plan=dict(at=now,pv=pv,target=target,generation=m.generation,
            dose_s=selected['dose'],context=selected['context'],mode=selected['mode'],raw_service=True,
            cost=selected['cost'],uncertainty=0.,allowed_upper=selected['allowed_upper'])
        return selected['dose']

    def _mist_short_declared_onset(self):
        cap=self._mist_timed_capability()
        return cap['onset_reserve_s'] if cap else max(1.,getattr(self,'mist_normal_feedback_gap_s',1.))

    def _mist_short_witness_compatible(self,fit):
        """A smaller timing bank cannot validate an uncertain old input basis."""
        m=self.response_model;identity=m._mist_fit_identity(fit)
        proof=fit.get('mist_waveform_proof',{}) if isinstance(fit,dict) else {}
        execution=fit.get('mist_execution_proof',{}) if isinstance(fit,dict) else {}
        if (tuple(proof.get('fit_identity',()))!=identity or tuple(execution.get('fit_identity',()))!=identity
                or proof.get('generation')!=execution.get('generation')):return False
        context=self._mist_timing_context('SHORT');samples=self._mist_short_proof_witness_samples()
        rows=[r for r in execution.get('requests',[]) if r.get('mode')=='SHORT'
            and tuple(r.get('context',()))==context and r.get('complete')]
        if not rows or not proof.get('requests'):return False
        if any(r.get('generation')!=proof.get('generation') for r in rows):return False
        witness_index={}
        for w in samples:
            if (w.get('kind')=='confirmed_positive_short_deadline' and tuple(w.get('context',()))==context
                    and w.get('generation')==proof.get('generation')
                    and all(isinstance(w.get(k),(int,float)) and not isinstance(w.get(k),bool)
                        and math.isfinite(w[k]) for k in ('onset_start_at','onset_window_s','first_positive_at'))
                    and w['onset_window_s']>=0.):
                key=(w['generation'],tuple(w['context']),w.get('enable_at'),w.get('confirmed_off_at'),w.get('requested_s'))
                witness_index[key]=w
        def witness(enabled,off,requested):
            return witness_index.get((proof.get('generation'),context,enabled,off,requested))
        for r in rows:
            w=witness(r.get('enabled_at'),r.get('off_at'),r.get('planned_s'))
            if w is None:return False
            native=w['onset_start_at']+w['onset_window_s']
            span=r.get('observed_span_s');positive=r.get('observed_positive_s')
            if (not isinstance(span,(int,float)) or not isinstance(positive,(int,float))
                    or not math.isfinite(span) or not math.isfinite(positive) or span<=0.
                    or abs(positive-span)>1e-8 or r['off_at']-span<native-1e-8
                    or r.get('first_positive_at',r['off_at']-span)!=w['first_positive_at']):return False
        for r in proof['requests']:
            if not isinstance(r,dict):return False
            w=witness(r.get('enabled_at'),r.get('off_at'),r.get('requested_s'))
            intervals=r.get('actual_intervals',())
            if w is None or not intervals:return False
            native=w['onset_start_at']+w['onset_window_s']
            if (not all(len(x)==3 and all(isinstance(v,(int,float)) and not isinstance(v,bool)
                        and math.isfinite(v) for v in x) and x[0]>=native-1e-8
                        and x[1]>x[0] and x[1]<=r['off_at']+1e-8 and 0.<x[2]<=1. for x in intervals)
                    or abs(sum((b-a)*p for a,b,p in intervals)-r.get('actual_positive_s',-1.))>1e-7):return False
        return True

    def _mist_short_full_reserve(self,include_onset=True,fit=None):
        """OFF latency plus future possible onset. Never below the existing bank."""
        context=(self._mist_quantum_s(),self._mist_startup_grace_s());margin=self._mist_latency_margin()
        rows=[r for r in getattr(self,"mist_typed_off_samples",[])
              if r.get("kind")=="confirmed_positive_short_deadline" and tuple(r.get("context",()))==context][-8:]
        def usable(v):return isinstance(v,(int,float)) and not isinstance(v,bool) and math.isfinite(v) and v>=0.
        if fit is not None and not self._mist_short_witness_compatible(fit):
            return margin+self._mist_short_declared_onset() if include_onset else margin
        if len(rows)>=3 and all(usable(r.get("onset_window_s")) and usable(r.get("off_latency_s")) for r in rows):
            off=max(r["off_latency_s"] for r in rows)
            return max(margin,off+max(r["onset_window_s"] for r in rows)) if include_onset else off
        return margin+self._mist_short_declared_onset() if include_onset else margin

    def _mist_short_past_onset(self,now,upper):
        self._mist_sync_short_onsets(now)
        rows=[r for r in self.response_model.mist_normal_onset_uncertainty
              if r.get('kind')=='unobserved_short_onset_bound_not_actual_energy']
        unknown,known=self.response_model._mist_onset_envelopes(now,rows)
        return unknown+self.response_model._mist_known_remaining(now,known),self._mist_short_possible_seconds(now)

    def _mist_far_completed(self,s,dose,start,end):
        """Distinct far requests of this dose with a verified whole receipt inside the span."""
        completed={(x['enabled_at'],x['off_at']) for x in getattr(self.response_model,'mist_request_execution_records',[])
            if x.get('complete') and x.get('completion_provenance')=='verified_SHORT_deadline_receipt'
                and x.get('planned_s')==dose and x.get('observed_positive_s',0.)>0.
                and abs(x.get('observed_positive_s',0.)-x.get('observed_span_s',-1.))<=1e-7}
        return len({(r['enabled_at'],r['off_at']) for r in s['records'] if r.get('far_lane') and r.get('dose_s')==dose
            and r.get('enabled_at') is not None and r.get('off_at') is not None and start<=r['enabled_at']
            and r['off_at']<=end and (r['enabled_at'],r['off_at']) in completed})

    def _mist_far_amplitude_evidence(self,now,s,far,dose):
        """Enough completed requests at this dose, all inside one window after the last change."""
        start=now-MIST_FAR_EVAL_WINDOW_S
        if start<far.get('amplitude_changed_at',float('-inf')):return False
        return self._mist_far_completed(s,dose,start,now-MIST_FAR_AMPLITUDE_RESPONSE_S)>=MIST_FAR_AMPLITUDE_REQUESTS

    def _mist_far_amplitude_step(self,now,s,far,rise,quantum):
        amplitude=far.get('amplitude',1)
        if rise is None or rise>=MIST_FAR_NET_HIGH_RH:
            if amplitude>1:far.update(amplitude=amplitude-1,amplitude_changed_at=now,coast_since=None)
        elif (rise<MIST_FAR_NET_LOW_RH and (amplitude+1)*quantum<1.
                and self._mist_far_amplitude_evidence(now,s,far,amplitude*quantum)):
            far.update(amplitude=amplitude+1,amplitude_changed_at=now)

    def _mist_far_larger_entry(self,now,pv,target,s,far,quantum):
        """One larger attempt from a stored q standdown, read from its own stamp and requests.

        The cooldown stays as it was. Fresh no-net evidence and full funding must hold now;
        a target change, a used stamp or larger water behind the standdown each refuse it.
        """
        until=far['cooldown_until'];failed=until-MIST_FAR_COOLDOWN_S
        m=self.response_model;candidate=s.get('candidate')
        upper=max(16.,m.mist_uncertain_gain_upper(m.fits.get(1)))
        if (far.get('larger_spent_for')==until or 2.*quantum>=1.
                or candidate and not s.get('candidate_failed') and now-candidate['frozen_at']<MIST_FAR_ARM_WINDOW_S
                or upper*(2.*quantum+self._mist_short_full_reserve())+1.>target+self.tuning.overshoot_limit-pv
                or self._mist_far_completed(s,quantum,failed-MIST_FAR_ARM_WINDOW_S,failed)<MIST_FAR_AMPLITUDE_REQUESTS
                or any(r.get('far_lane') and r.get('enabled_at') is not None and r.get('dose_s',0.)>quantum
                       and failed-MIST_FAR_ARM_WINDOW_S<=r['enabled_at']<=failed for r in s['records'])):return False
        rise=self._mist_far_lane_net_rise(now,MIST_FAR_ARM_WINDOW_S,s);far['net_rise']=rise
        if rise is None or rise>=MIST_FAR_NET_LOW_RH:return False
        far.update(rung=len(MIST_FAR_SPACING_S)-1,changed_at=now,stalls=0,amplitude=2,amplitude_changed_at=now,
            coast_since=None,larger_spent_for=until,status='larger_after_q_failure')
        return True

    def _mist_far_larger(self,now,far,quantum,upper,room,committed,old_upper,rise):
        """(dose,reserve,cost) at full price, False to withhold all water, or None for q.

        Whether a dose can ever fit is judged empty: no old input, past onset, rise or quota,
        all of which decay. While the selected dose is unfunded nothing is permitted, so old
        mass only ages. A coast ends at real ENABLE or standdown, never by clearing anything.
        """
        if far.get('amplitude',1)<2:return None
        full=self._mist_short_full_reserve();selected=False
        for step in range(far['amplitude'],1,-1):
            exposure=step*quantum+full
            if step*quantum>=1. or upper*exposure+1.>room or exposure>12.:continue
            cost=old_upper+upper*exposure+1.+rise
            if committed+exposure<=12. and cost<=room:return step*quantum,full,cost
            selected=True;break
        if not selected and far.get('coast_since') is None:
            if now>=far.get('cooldown_until',float('-inf')):return None
            # Entered during a q cooldown: when larger cannot fit, that cooldown still applies.
            far.update(rung=0,stalls=0,amplitude=1,status='larger_unfundable')
            return False
        # PV noise may briefly make the selected dose unfundable; the bound still ends the wait.
        if far.get('coast_since') is None:far['coast_since']=now
        if now-far['coast_since']>MIST_FAR_COAST_S:
            until=now+MIST_FAR_COOLDOWN_S
            far.update(rung=0,stalls=0,amplitude=1,coast_since=None,status='coast_expired',cooldown_until=until,larger_spent_for=until)
        else:far['status']='coast_to_fund'
        return False

    def _mist_far_lane_net_rise(self,now,window,s):
        """Block-mean RH change over one whole window; None when not attributable."""
        rows=[x for x in s['buffer'] if 0.<=now-x[0]<=window]
        if (len(rows)<12 or rows[-1][0]-rows[0][0]<.9*window
                or any(b[0]-a[0]>15. for a,b in zip(rows,rows[1:]))
                or sum(x[3] for x in rows)<.9*len(rows)
                or max(x[2] for x in rows)-min(x[2] for x in rows)>1.
                or any(d<0 and p>0. and b>now-window for a,b,d,p,g in self.response_model.history)):return None
        early=[x[1] for x in rows if x[0]<=rows[0][0]+60.]
        late=[x[1] for x in rows if x[0]>=now-60.]
        return sum(late)/len(late)-sum(early)/len(early)

    def _mist_far_lane_state(self,now,pv,target,s,context,temperature):
        """Spacing ladder from measured net RH; a per-dose peak can never move it."""
        far=s.get('far_lane')
        if not isinstance(far,dict):
            far=s['far_lane']=dict(rung=0,target=target,changed_at=now,evaluated_at=now,next_check_at=now,
                stalls=0,pulses=0,net_rise=None,status='idle',development=False)
        gap=now-far['evaluated_at']>60.
        far['evaluated_at']=now
        envelope=s.get('envelope')
        qualified=bool(envelope and not s.get('candidate_failed') and tuple(envelope['context'])==context
            and max(0.,envelope['temperature_range'][0]-temperature,temperature-envelope['temperature_range'][1])<=1.
            and max(0.,envelope['pv_range'][0]-pv,pv-envelope['pv_range'][1])<=10.)
        blocked=('target_changed' if far['target']!=target else 'evaluation_gap' if gap else
            'near_target' if target-pv<=MIST_FAR_MIN_DEFICIT_RH else 'qualified_route' if qualified else
            'raw_inhibited' if s['inhibited'] else 'no_short_quantum' if context[0]>=1. else None)
        if blocked:
            if far['rung']:far.update(rung=0,changed_at=now,stalls=0)
            if blocked=='target_changed':far['larger_spent_for']=far.get('cooldown_until')
            far.update(target=target,status=blocked)
            return far
        if not far['rung']:
            if now<far['next_check_at']:return far
            far['next_check_at']=now+30.
            if now<far.get('cooldown_until',float('-inf')):
                if self._mist_far_larger_entry(now,pv,target,s,far,context[0]):return far
                far['status']='cooldown';return far
            candidate=s.get('candidate')
            if (candidate and not s.get('candidate_failed')
                    and now-candidate['frozen_at']<MIST_FAR_ARM_WINDOW_S):
                far['status']='cohort_candidate_grace';return far  # A frozen 2+2 keeps its chance to finish.
            rise=self._mist_far_lane_net_rise(now,MIST_FAR_ARM_WINDOW_S,s);far['net_rise']=rise
            # Distinct completed actual requests: one dose split across history
            # segments or generations is still one dose, and permission is not water.
            delivered=len({(r['enabled_at'],r['off_at']) for r in getattr(self.response_model,'mist_request_execution_records',[])
                if r.get('complete') and r.get('observed_positive_s',0.)>0.
                    and now-MIST_FAR_ARM_WINDOW_S<=r['enabled_at'] and r['off_at']<=now})
            if rise is None or delivered<2 or rise>=MIST_FAR_NET_LOW_RH:
                far['status']='no_stall_evidence';return far
            far.update(rung=1,changed_at=now,stalls=0,status='armed_no_net_rise',amplitude=1,coast_since=None)
            return far
        if now-far['changed_at']<MIST_FAR_EVAL_WINDOW_S:return far
        rise=self._mist_far_lane_net_rise(now,MIST_FAR_EVAL_WINDOW_S,s)
        since=far['changed_at'];far.update(net_rise=rise,changed_at=now)
        self._mist_far_amplitude_step(now,s,far,rise,context[0])
        if (far.get('coast_since') is not None and rise is not None and rise<MIST_FAR_NET_LOW_RH
                and not any(r.get('far_lane') and r.get('enabled_at') is not None and r['enabled_at']>=since for r in s['records'])):
            far['status']='coast_no_new_water';return far  # No water since the last window: no new evidence.
        if rise is None:far.update(rung=far['rung']-1,stalls=0,status='evidence_unavailable')
        elif rise>=MIST_FAR_NET_HIGH_RH:far.update(rung=far['rung']-1,stalls=0,status='net_rise_relax')
        elif rise>=MIST_FAR_NET_LOW_RH:far.update(stalls=0,status='net_rise_hold')
        elif far['rung']<len(MIST_FAR_SPACING_S)-1:far.update(rung=far['rung']+1,stalls=0,status='no_net_rise_escalate')
        else:
            far.update(stalls=far['stalls']+1,status='no_net_rise_at_top')
            if far['stalls']>=MIST_FAR_STALL_LIMIT:
                # No cause is claimed: stop escalating and return to isolated RAW service.
                far.update(rung=0,stalls=0,status='no_net_progress',cooldown_until=now+MIST_FAR_COOLDOWN_S)
        return far

    def _mist_far_lane_dose(self,now,pv,target):
        """Non-cohort generic MIN that may deliberately preempt RAW isolation.

        Every permission pays all old U + upper*(q+reserve) + the RAW +1 margin +
        rise against the ordinary allowance, inside the shared 12s/900s wetting quota.
        Six non-far bootstrap permissions still block it; its own records leave that
        cohort count, with the spacing ladder as their separate limit. Its water stays
        at record upper/90/90 for every later route. Returns (holding,dose): while
        holding, nothing else may admit unqualified water.
        """
        self._mist_sync_short_onsets(now)
        m=self.response_model;s=m.mist_feedback_service
        context=self._mist_timing_context('SHORT');quantum=context[0]
        temperature=m.environment_samples[-1][1]
        far=self._mist_far_lane_state(now,pv,target,s,context,temperature)
        if not far['rung']:
            if far.get('amplitude',1)>1:far.update(amplitude=1,amplitude_changed_at=now,coast_since=None)
            return now<far.get('quarantine_until',float('-inf')),None
        recent=[r for r in s['records'] if 0.<=now-r['reserved_at']<=900.]
        if (sum(not r.get('envelope') and not r.get('far_lane') for r in recent)>=6
                or any(r.get('enabled_at') is None and not r.get('closed') for r in s['records'])):return True,None
        latest=max([r['reserved_at'] for r in s['records']]+[a for a,b,d,p,g in m.history if d==1 and p>0.],default=float('-inf'))
        if now-latest<MIST_FAR_SPACING_S[far['rung']]:return True,None
        reserve=self._mist_short_full_reserve()
        actual,reserved=self._mist_short_quota_usage(now,recent)
        unknown,known=m._mist_pending_envelopes(now,m.fits.get(1));old_upper=unknown+m._mist_known_remaining(now,known)
        rise=max(0.,m.local_rate(now,30.) or 0.)*90.
        upper=max(16.,m.mist_uncertain_gain_upper(m.fits.get(1)))
        allowed_upper=self.tuning.overshoot_limit
        larger=self._mist_far_larger(now,far,quantum,upper,target+allowed_upper-pv,actual+reserved,old_upper,rise)
        if larger is False:return True,None
        dose,reserve,cost=larger or (quantum,reserve,old_upper+upper*(quantum+reserve)+1.+rise)
        if actual+reserved+dose+reserve>12. or cost>target+allowed_upper-pv:return True,None
        self.mist_service_candidate=dict(far_lane=True,dose=dose,mode='SHORT',reserve=reserve,exposure=dose+reserve,
            context=context,cost=cost,upper_gain=upper,allowed_upper=allowed_upper,envelope=None,
            pool_extra=0.,pool_ids=[],old_upper=old_upper,incoming=0.,context_entry=False,
            physical_context=(temperature,pv),incoming_uncovered=0.)
        self.mist_current_fit=True;self.mist_continue_allowed=False
        self.mist_headroom_blocked=False;self.mist_unknown_blocked=False
        self.mist_selected_predictor=None;self.mist_selected_execution_mode='SHORT'
        self.mist_admission_plan=dict(at=now,pv=pv,target=target,generation=m.generation,
            dose_s=dose,context=context,mode='SHORT',raw_service=True,far_lane=True,
            cost=cost,uncertainty=0.,allowed_upper=allowed_upper)
        return True,dose

    def _mist_service_owns_admission(self,now,target):
        """Exact RAW-side reasons a new unqualified legacy dose must wait."""
        s=getattr(self.response_model,'mist_feedback_service',None)
        if not isinstance(s,dict):return False
        if any(not r.get('closed') and not r.get('observation_ready') for r in s['records']):return True
        candidate=s.get('candidate')
        if candidate and now<=candidate['frozen_at']:return True  # The sample that froze TRAIN#2.
        far=s.get('far_lane')
        if not isinstance(far,dict):return False
        # Physical far water outlives any allocator gate: a RAW top gate or target
        # edit must not release legacy water during its quarantine.
        if now<far.get('quarantine_until',float('-inf')):return True
        return bool(far['rung'] and far['target']==target and now-far['evaluated_at']<=15.)

    def _mist_selected_authority(self,now,fit,force_stop):
        """This sample's selected known route if fully current, else None. Grants nothing."""
        try:
            plan=getattr(self,'mist_admission_plan',None);model=self.response_model
            selected=getattr(self,'mist_selected_predictor',None)
            if (force_stop or not plan or plan.get('raw_service') or plan.get('context_bridge') or plan.get('at')!=now
                    or fit is None or selected is None or plan.get('generation')!=model.generation
                    or getattr(self,'mist_failed_power_attempts',0)>=8
                    or not model.mist_prediction_confident(fit)
                    or model._mist_fit_identity(selected)!=model._mist_fit_identity(fit)
                    or tuple(plan['fit_identity'])!=model._mist_fit_identity(fit)
                    or tuple(plan['context'])!=self._mist_timing_context(plan['mode'])):return None
            domain=model.mist_execution_domain(fit,plan['mode'],plan['context'])
            if domain is None or not domain['minimum_request_s']<=plan['dose_s']<=domain['input_upper_s']:return None
            return ('verified:'+plan['mode']+'/min'+format(domain['minimum_request_s'],'.3g')
                +'/L'+format(domain['input_upper_s'],'.3g'))
        except Exception:
            return None  # Diagnostic failure keeps the original warning.

    def _mist_evidence_token(self,now,include_gate=True):
        """Stored outcomes only: the latest fit-gate failure and recent refutation."""
        def num(value):return '?' if value is None else format(value,'.3g')
        m=self.response_model;parts=[]
        gate=getattr(m,'last_mist_fit_gate',None)
        if include_gate and isinstance(gate,dict):
            parts.append('fg:'+('+'.join(gate.get('failed',[])) or 'ok')+'/g'+num(gate.get('gain'))
                +'/se'+num(gate.get('standard_error'))+'/r'+num(gate.get('rmse')))
        log=getattr(m,'mist_refutation_log',None)
        if log and now-log[-1]['at']<=1800.:
            parts.append('ref:g'+num(log[-1].get('gain'))+'/in'+num(log[-1].get('challenge_positive_s'))
                +'/oob'+num(log[-1].get('out_of_authority_s'))+'/L'+num(log[-1].get('input_authority_s')))
        return '|'.join(parts) or None

    def _mist_planner_token(self,now,requested,reason):
        """Same-frame planner values only: nothing is evaluated or priced again here."""
        trace=getattr(self,'mist_planner_trace',None)
        if not isinstance(trace,dict) or trace.get('at')!=now:return None
        def num(value):return '?' if value is None else format(value,'.4g')
        plan=getattr(self,'mist_admission_plan',None) or {}
        if plan.get('at')!=now:plan={}
        selected=trace.get('selected') or {};rows=trace.get('rows',[])
        row=(next((r for r in rows if r['mode']==selected.get('mode')),None)
             or next((r for r in rows if r['own']),None) or (rows[0] if rows else None))
        regime=('far16' if plan.get('far_lane') else 'raw16' if plan.get('raw_service') else 'bridge' if plan.get('context_bridge')
                else 'center2.5' if plan.get('centered_minimum') else 'known1' if plan else 'none')
        parts=['pt@'+format(now,'.3f'),str(trace.get('status')),'reg='+regime,'req='+str(requested),'why='+str(reason)]
        if row:
            excess=max(0.,row['minimum']+row['reserve']-row['limit'])
            parts.append('m='+row['mode']+'/q'+num(row['minimum'])+'/rS'+num(row['reserve'])+'/L'+num(row['limit'])+'/x'+num(excess)
                +'/U'+num(row['unknown'])+'/K'+num(row['known'])+'/n'+num(row['new_cost'])+'/c'+num(row['cost'])+'/h'+num(row['headroom'])
                +'/u'+num(row['uncertainty'])+'/r'+num(row['rise'])+'/F'+num(row['F0'])+'/P'+num(row['preview'])
                +'/own'+str(int(row['own']))+'/dem'+str(int(row['demonstrated']))+'/net'+str(int(row['net']))+'/o='+row['outcome'])
        if selected:
            parts.append('sel='+selected['mode']+':'+num(selected['dose'])+'/c'+num(selected['cost'])+'/sup'+str(int(bool(selected['supported']))))
        service=getattr(self,'mist_service_candidate',None)
        if plan.get('raw_service') and isinstance(service,dict):
            parts.append('svc=U'+num(service.get('old_upper'))+'/rS'+num(service.get('reserve'))+'/c'+num(service.get('cost'))+'/up'+num(service.get('upper_gain')))
        return ' '.join(parts)[:320]

    def _mist_far_lane_token(self,engaged_only=False):
        """Stored far-lane state only; no allocation or model evaluation."""
        s=getattr(self.response_model,'mist_feedback_service',None)
        far=s.get('far_lane') if isinstance(s,dict) else None
        if not isinstance(far,dict) or engaged_only and not (far.get('rung') or far.get('development')):return None
        rise=far.get('net_rise')
        return ('far:r'+str(far.get('rung'))+'/p'+str(far.get('pulses'))+'/n'+('?' if rise is None else format(rise,'.3g'))
            +'/'+str(far.get('status'))+('/DEV' if far.get('development') else '')
            +('/a'+str(far['amplitude']) if far.get('amplitude',1)>1 else '')
            +('/coast' if far.get('coast_since') is not None else ''))

    def _reserve_mist_raw_service(self,now,pv,target):
        selected=self.mist_service_candidate;s=self.response_model.mist_feedback_service
        s['permissions']+=1
        if selected['context_entry']:s.setdefault('entry_contexts',[]).append(selected['physical_context'])
        samples=[row for row in s['buffer'] if now-row[0]<=60.]
        r=dict(selected,reserved_at=now,pv=pv,target=target,generation=self.response_model.generation,
            quantum=self._mist_quantum_s(),dose_s=selected['dose'],whole=True,samples=samples,
            envelope_snapshot=selected['envelope'],covered_span=(selected['envelope']['actual_span'] if selected['envelope'] else 0.))
        if r['envelope_snapshot'] is not None:r['pool_ids']=list(set(r['pool_ids']+[now]))
        hypothesis=selected['envelope'] or s.get('candidate')
        if selected.get('far_lane'):
            r['whole']=False
            s['far_lane']['last_reserved_at']=now
        elif (hypothesis and hypothesis.get('timing_policy')=='paid-timing-v1' and now>hypothesis['frozen_at']
                and tuple(selected['context'])==tuple(hypothesis['context']) and selected['dose']==r['quantum']):
            r['timing_excess_coverage']=dict(frozen_at=hypothesis['frozen_at'],reference_span=hypothesis['actual_span'],
                reserved_exposure=r['exposure'],upper_gain=selected['upper_gain'],context=selected['context'])
        s['records'].append(r)  # Before positive permission; no ACK-time refill.

    def _mist_context_bridge_dose(self,now,pv,target,active,*,warranted=False,mode='hold'):
        """One prior-transfer lease, then only fresh local conditional proof.

        Controlled-trial host precondition: unchanged verified device/profile
        and common full-MV software actuation. This does NOT attest a profile
        from invented pure fields or claim an old target's prediction proof.
        """
        self._mist_sync_short_onsets(now)
        self.mist_bridge_candidate=None
        if (self.kind!='humidity' or mode!='hold' or not warranted or self._mist_quantum_s()>=1.
                or self._mist_timed_capability() is None
                or self.diagnostics.get('feedback_basis')!='pair_mean'):return None
        model=self.response_model;context=self._mist_timing_context('SHORT');quantum=context[0]
        if not model.environment_samples or not 0.<=now-model.environment_samples[-1][0]<=3.:return None
        temperature=model.environment_samples[-1][1]
        state=getattr(model,'mist_context_bridge',None)
        if active and not self._mist_bridge_active():return None
        used=set(tuple(row) for row in getattr(model,'mist_bridge_lease_keys',[]))
        choices=[]
        for key,fit in model.models.items():
            if not isinstance(key,tuple) or len(key)!=2 or key[1]!=1 or key[0]==model.generation or not isinstance(fit,dict):continue
            generation=key[0];identity=model._mist_fit_identity(fit);lease_key=(generation,identity)
            same=bool(isinstance(state,dict) and tuple(state['lease_key'])==lease_key and state['generation']==model.generation)
            if same:
                if state.get('refuted'):continue
                if not active and (not state.get('validation') or any(r.get('validated_at') is None for r in state.get('requests',[]))):continue
            elif lease_key in used or active:continue
            if (model._fit_untrusted(fit) or fit.get('reference_transfer')
                    or fit.get('validation_kind')!='chronological_heldout'
                    or model._qualified_mist_request_in_generation(fit,generation) is None):continue
            prediction=fit.get('mist_prediction_proof',{});execution=fit.get('mist_execution_proof',{})
            if (not prediction.get('available') or prediction.get('generation')!=generation
                    or tuple(prediction.get('fit_identity',()))!=identity
                    or execution.get('kind')!='conditional_request_timing_domain'
                    or execution.get('generation')!=generation or tuple(execution.get('fit_identity',()))!=identity):continue
            reference=fit.get('temperature_reference');scope=fit.get('temperature_scope_c',2.);region=fit.get('operating_pv_range')
            if (not isinstance(reference,(int,float)) or not isinstance(scope,(int,float))
                    or not math.isfinite(reference) or not math.isfinite(scope) or scope<=0.
                    or abs(temperature-reference)>scope or not isinstance(region,(list,tuple)) or len(region)!=2
                    or any(not isinstance(v,(int,float)) or not math.isfinite(v) for v in region)
                    or region[0]>region[1] or max(0.,region[0]-pv,pv-region[1])>10.):continue
            rows=[r for r in execution.get('requests',[]) if r.get('complete') and r.get('mode')=='SHORT'
                  and tuple(r.get('context',()))==context]
            if not rows:continue
            minimum=min(r['planned_s'] for r in rows);limit=max(r['executed_request_s']+r['timing_bound_s'] for r in rows)
            if abs(minimum-quantum)>1e-9:continue
            original=fit['mist_waveform_proof']['requests']
            if any(p!=1. for r in original for a,b,p in r['actual_intervals']):continue
            common=[r for r in getattr(model,'mist_request_execution_records',[]) if r.get('generation')==model.generation
                and r.get('complete') and r.get('mode')=='SHORT' and tuple(r.get('context',()))==context
                and r.get('observed_span_s',0.)>0. and abs(r.get('observed_positive_s',0.)-r['observed_span_s'])<=1e-7]
            if not common:continue  # Do not infer changed-SP saturation from pairmean alone.
            reserve=self._mist_short_full_reserve(not active or getattr(self,'mist_power_started_at',None) is None,fit=fit)
            if quantum+reserve>limit:continue
            if not same:
                remaining,attempts_exhausted=model.mist_verification_remaining()
                epoch=getattr(model,'mist_acquisition_epoch',None)
                acquisition_spent=bool(epoch and not epoch.get('closed')
                    and (epoch['powered_s']+quantum+reserve>MIST_UNKNOWN_ON_BUDGET_S
                         or epoch['attempts']>=math.ceil(MIST_UNKNOWN_ON_BUDGET_S/quantum)))
                if not (attempts_exhausted or remaining<quantum+reserve or acquisition_spent):continue
            upper=max(16.,fit['gain']+2.*fit.get('gain_standard_error',0.))
            unknown,known=model._mist_pending_envelopes(now,model.fits.get(1))
            uncertainty=max(.1,2.*fit.get('rmse',0.),2.*fit.get('validation_rmse',0.))
            rise=model.mist_positive_rise_bound(now,pv,fit)
            cost=unknown+model._mist_known_remaining(now,known)+upper*(quantum+reserve)
            if pv+cost+uncertainty+rise>target+self.tuning.overshoot_limit:continue
            choices.append(dict(fit=fit,generation=generation,identity=identity,lease_key=lease_key,
                same=same,domain=dict(minimum_request_s=minimum,input_upper_s=limit),upper=upper,
                cost=cost,uncertainty=uncertainty+rise,context=context,dose=quantum))
        if not choices:return None
        chosen=min(choices,key=lambda p:(p['cost'],p['fit'].get('validation_rmse',1.)))
        self.mist_bridge_candidate=chosen
        self.mist_current_fit=True;self.mist_continue_allowed=False
        self.mist_headroom_blocked=False;self.mist_unknown_blocked=False
        self.mist_selected_predictor=chosen['fit'];self.mist_selected_execution_mode='SHORT'
        self.mist_selected_execution_limit=chosen['domain']['input_upper_s']
        self.mist_selected_execution_minimum=chosen['dose'];self.mist_selected_execution_context=context
        self.mist_admission_plan=dict(at=now,pv=pv,target=target,generation=model.generation,
            context=context,fit_identity=chosen['identity'],mode='SHORT',dose_s=chosen['dose'],
            cost=chosen['cost'],uncertainty=chosen['uncertainty'],centered_minimum=False,
            allowed_upper=self.tuning.overshoot_limit,minimum_s=chosen['dose'],context_bridge=True)
        return chosen['dose']

    def _reserve_mist_context_bridge(self,now,target):
        candidate=getattr(self,'mist_bridge_candidate',None)
        if candidate is None:return
        model=self.response_model
        if candidate['same']:bridge=model.mist_context_bridge
        else:
            keys=getattr(model,'mist_bridge_lease_keys',[])
            keys.append(candidate['lease_key']);model.mist_bridge_lease_keys=keys
            bridge=dict(lease_key=candidate['lease_key'],archive_generation=candidate['generation'],
                archive_identity=candidate['identity'],generation=model.generation,reserved_at=now,
                upper_gain=candidate['upper'],domain=candidate['domain'],requests=[],supported_ids=[],
                kind='one_local_prior_transfer_then_current_response_validation')
            model.mist_context_bridge=bridge
        # Reserve BEFORE returning positive permission. Failed wire/ACK/defer
        # cannot repeat a lease even when transitionON never arrives.
        bridge['requests'].append(dict(decision_at=now,target=target,generation=model.generation,
            dose_s=candidate['dose'],context=candidate['context'],enabled_at=None))

    def _mist_indicated_active(self):
        state=getattr(self.response_model,'mist_indicated_feedback',None)
        rows=state.get('requests',[]) if isinstance(state,dict) else []
        return bool(rows and rows[-1].get('enabled_at')==self.last_transition
            and rows[-1].get('off_at') is None and self.direction>0)

    def _mist_indicated_plan_matches(self,now,pv,target):
        p=getattr(self,'mist_admission_plan',None)
        return bool(p and p.get('indicated_feedback') and p['at']==now and p['pv']==pv
            and p['target']==target and p['generation']==self.response_model.generation
            and p['dose_s']==self.minimum_on_s(1)
            and p['context']==self._mist_timing_context(p['mode']))

    def _mist_native_thermal_startup(self):
        """Native measured readiness permits engineering tracking, never a fit.

        The native owner supplies this current-frame scope. It does not replace
        external pending, actual input, possible input or any model certificate.
        """
        scope=getattr(self,'mist_native_thermal_startup_scope',None)
        return bool(getattr(self,'mist_native_thermal_startup_ready',False) is True
            and getattr(self,'mist_native_thermal_startup_policy',None)==NATIVE_THERMAL_STARTUP_POLICY
            and isinstance(scope,tuple) and len(scope)==6)

    def _mist_indicated_observe(self,now,pv,allowed,mode):
        """Collect genuine feedback during decision and native idle frames.

        This does not allocate, fit, infer input or advance a learning window.
        Ineligible/context-changing observations revoke only this tracking role;
        actual requests, water, proofs and history stay in their original owners.
        """
        if self.kind!='humidity':return False
        m=self.response_model;state=getattr(m,'mist_indicated_feedback',None)
        if not isinstance(state,dict):return False
        if state.get('samples') and now<state['samples'][-1][0]:return False
        temperature=m.environment_samples[-1][1] if m.environment_samples else None
        # Engineering regulation domain, NOT a measured temperature setpoint.
        # Any true target+/-2C cycle lies within this four-degree measured span.
        startup_ready=self._mist_native_thermal_startup()
        thermal=[T for t,T in m.environment_samples if 0.<=now-t<=(60. if startup_ready else 180.)]
        domain=bool(thermal and max(thermal)-min(thermal)<=4.+1e-9)
        valid=bool((allowed or startup_ready) and mode=='hold' and self.diagnostics.get('feedback_basis')=='pair_mean'
            and isinstance(pv,(int,float)) and not isinstance(pv,bool) and math.isfinite(pv)
            and temperature is not None and 0.<=now-m.environment_samples[-1][0]<=3.
            and (m.compensation_ready(now) or startup_ready) and domain and self._mist_timed_capability() is not None
            and getattr(self,'mist_failed_power_attempts',0)<8)
        centre=(min(thermal)+max(thermal))/2. if thermal else temperature
        context=(centre,self._mist_quantum_s(),self._mist_startup_grace_s())
        changed=bool(state.get('context') and context[1:]!=state['context'][1:])
        changed=changed or state.get('target',self.target)!=self.target
        reclassified=state.get('generation',m.generation)!=m.generation
        state.setdefault('maintenance_duty',0.)
        state.setdefault('centering_bias_rh',0.)
        state.update(mode=mode,target=self.target,generation=m.generation)
        if not valid or changed:
            state.update(engaged=False,rung=0,window_at=None,context=context if valid else None,
                samples=[],maintenance_duty=0.,centering_bias_rh=0.,coast_pending=None,coast_evidence=[],coast_scale=1.,status='context_observe')
            return False
        # Invalidate even when the caller subsequently returns to ordinary
        # DRY control before evaluating a brake; real idle feedback counts too.
        if self.target is not None and pv>=self.target+.5:
            # A transient peak stops MIST without erasing the bounded
            # compensation needed by the actual signed mean.
            state.update(coast_pending=None,coast_evidence=[],coast_scale=1.)
        if reclassified:
            # A fitted-model epoch is not the authority for indicated feedback.
            # Rebind future role requests; never reprice/rewrite old requests.
            state.update(coast_pending=None,coast_evidence=[],coast_scale=1.)
        state['context']=context
        if not state['samples']:
            service=getattr(m,'mist_feedback_service',{})
            state['samples']=[(t,h,T) for t,h,T,a in service.get('buffer',[])
                if a and 0.<=now-t<=900. and abs(T-centre)<=2.+1e-9]
        # A queued earlier observation cannot rewind or overwrite this window.
        if not state['samples'] or now-state['samples'][-1][0]>=2.5:
            state['samples'].append((now,pv,temperature))
        state['samples']=[r for r in state['samples'] if now-r[0]<=900.]
        return True

    def _mist_indicated_brake(self,now,pv,target,rate):
        """Calibrate indicated peak forecasts, not a tail/gain certificate.

        Completed nonoverlapping ninety-second tracking episodes may disprove
        a sustained-rate extrapolation. Subsequent positive water is retained:
        this is a closed-loop realized-peak comparison, not an isolated coast.
        One RH engineering tracking margin covers each observed peak increment;
        it is not a sensor calibration or a physical repeatability bound.
        All physical-input costs and the instantaneous goal brake remain.
        """
        m=self.response_model;s=m.mist_indicated_feedback
        bias=s.get('centering_bias_rh',0.)
        raw_stop=target-.5+min(.75,bias)
        forecast_stop=target-.25+bias
        evidence=s.setdefault('coast_evidence',[]);pending=s.get('coast_pending')
        last_dry=max((b for a,b,d,p,g in m.history if d<0 and p>0.),default=float('-inf'))
        # Native history and evidence both retain nine hundred seconds. A
        # DRY episode does not become irrelevant merely because ninety elapsed.
        temperature=m.environment_samples[-1][1]
        evidence=[r for r in evidence if r['at']>last_dry
            and isinstance(r.get('temperature'),(int,float)) and not isinstance(r.get('temperature'),bool)
            and math.isfinite(r['temperature']) and abs(temperature-r['temperature'])<=.5]
        if pending is not None and abs(temperature-pending['temperature'])>.5:
            pending=None;s['coast_pending']=None
        s['coast_evidence']=evidence
        dry=any(d<0 and p>0. and b>now-90. for a,b,d,p,g in m.history)
        recent=[r for r in s['samples'] if now-90.<=r[0]<=now]
        unstable=bool(not recent or max(r[2] for r in recent)-min(r[2] for r in recent)>.5
            or any(not 0.<b[0]-a[0]<=10. for a,b in zip(recent,recent[1:])))
        if dry or unstable or pv>=target+.5 or (pending is not None and pv>=pending['forecast']+1.):
            evidence=[];s['coast_evidence']=evidence;s['coast_pending']=None
            pending=None
        if pending is not None and now>=pending['at']+90.:
            points=[(pending['at'],pending['pv'],pending['temperature'])]+[
                r for r in s['samples'] if pending['at']<r[0]<=pending['at']+90.]
            observed=(len(points)>=20 and points[-1][0]>=pending['at']+87.
                and all(0.<b[0]-a[0]<=10. for a,b in zip(points,points[1:]))
                and max(r[2] for r in points)-min(r[2] for r in points)<=.5
                and not any(d<0 and p>0. and b>pending['at'] and a<pending['at']+90.
                    for a,b,d,p,g in m.history))
            input_s=sum(max(0.,min(b,pending['at']+90.)-max(a,pending['at']))*p
                for a,b,d,p,g in m.history if d>0 and p>0.)
            if observed:
                peak=max(r[1] for r in points)
                if peak>=pending['forecast']+1. or peak>=target+.5:
                    evidence=[];s['coast_evidence']=evidence
                elif (input_s>0. and peak<target+.5
                        and sum(r[1] for r in points)/len(points)<target-.25 and pending['rise']>=1.
                        and pending['pv']+pending['rise']>peak+1.):
                    ratio=min(1.,(max(0.,peak-pending['pv'])+1.)/pending['rise'])
                    evidence.append(dict(at=pending['at']+90.,ratio=ratio,rate=pending['rate'],
                        observed_input_s=input_s,temperature=pending['temperature']))
                    s['coast_evidence']=evidence=evidence[-4:]
            else:
                evidence=[];s['coast_evidence']=evidence
            s['coast_pending']=None
        evidence=[r for r in evidence if 0.<=now-r['at']<=900.]
        s['coast_evidence']=evidence
        scale=(max(r['ratio'] for r in evidence) if len(evidence)>=2
            and rate<=max(r['rate'] for r in evidence) else 1.)
        s['coast_scale']=scale
        # A new source/context starts at the original horizon. No historical
        # coefficient/proof is granted by these empirical tracking outcomes.
        raw_brake=pv+rate*90.>=forecast_stop
        if (s.get('coast_pending') is None and not dry and not unstable and pv<raw_stop
                and rate>0. and raw_brake):
            s['coast_pending']=dict(at=now,pv=pv,temperature=m.environment_samples[-1][1],
                rate=rate,rise=rate*90.,forecast=pv+rate*90.*scale)
        return bool(pv>=raw_stop or pv+rate*90.*scale>=forecast_stop)

    def _mist_indicated_wetting(self,now,state,dose):
        """One full-price wetting calculation for admission and antiwindup."""
        native=getattr(self,'mist_native_wetting_s',None)
        if (isinstance(native,bool) or not isinstance(native,(int,float))
                or not math.isfinite(native) or native<0.):return None
        reserve=self._mist_short_full_reserve() if dose<1. else self._mist_timed_reserve_s()
        recent=[r for r in state['requests'] if now-r['reserved_at']<=900.]
        recent+=[r for r in getattr(self.response_model,'mist_feedback_service',{}).get('records',[])
            if now-r['reserved_at']<=900.]
        actual,reserved=self._mist_short_quota_usage(now,recent)
        return reserve,dose+reserve,max(actual+reserved,native)

    def _mist_indicated_far_ramp(self,now,pv,target,state):
        """Earlier weak-response review only while the whole window is far.

        This changes observation cadence, not the dose ceiling, wetting price,
        response model or brake. Its progress threshold preserves the original
        180-second review's rate by using the actual separation of thirty-
        second endpoint blocks. A healthy rise cannot become weak merely
        because the observation window is shorter.
        """
        if not state.get('engaged') or state.get('rung',0)>=4 or target-pv<=5.:
            return False
        start=state.get('far_ramp_window_at',state.get('window_at'))
        if start is None or now-start<90.:
            return False
        window=[r for r in state['samples'] if max(now-90.,start)<=r[0]<=now]
        if not window or now-window[0][0]<87.5:
            return False
        state['far_ramp_window_at']=now
        if (len(window)<24 or now-window[-1][0]>3.
                or any(not 0.<b[0]-a[0]<=5. for a,b in zip(window,window[1:]))
                or max(r[2] for r in window)-min(r[2] for r in window)>1.5
                or any(target-r[1]<=5. for r in window)):
            return False
        first=[r for r in window if r[0]<=window[0][0]+30.]
        last=[r for r in window if r[0]>=now-30.]
        separation=sum(r[0] for r in last)/len(last)-sum(r[0] for r in first)/len(first)
        motion=sum(r[1] for r in last)/len(last)-sum(r[1] for r in first)/len(first)
        desired_motion=max(.5,min(3.,.2*max(0.,target-pv)))*separation/150.
        if separation<=0. or motion>=desired_motion:
            return False
        m=self.response_model;quantum=self._mist_quantum_s();waveform=self._mist_mode_for_dose(quantum)
        powered=sum(max(0.,min(b,now-30.)-max(a,window[0][0]))*p
            for a,b,d,p,g in m.history if d==1 and p>0.)
        completed=any(r.get('complete') and r.get('planned_s')==quantum and r.get('mode')==waveform
            and tuple(r.get('context',()))==self._mist_timing_context(waveform)
            and r.get('completion_provenance') in ('verified_SHORT_deadline_receipt','verified_TIMED_LONG_deadline_receipt')
            and r.get('first_positive_at') is not None and r.get('off_at') is not None
            and window[0][0]<=r['first_positive_at']<r['off_at']<=now-30.
            and r.get('observed_positive_s',0.)>=quantum
            for r in getattr(m,'mist_request_execution_records',[]))
        if (not completed or powered<max(.5,2.*quantum)
                or now-state.get('far_ramp_last_step_at',float('-inf'))<90.):
            return False
        state['rung']=min(4,state['rung']+1)
        state['far_ramp_last_step_at']=now
        return True

    def _mist_indicated_feedback_dose(self,now,pv,target,active,*,warranted,allowed,mode):
        """Indicated tracking policy; never a latent-water or model certificate.

        All water and proof remain in the ordinary model. This separate policy
        may spend a finite rolling engineering wetting allowance despite its
        worst-case endpoint envelope. No scalar here reduces that envelope.
        """
        if self.kind!='humidity':return None
        m=self.response_model
        state=getattr(m,'mist_indicated_feedback',None)
        if state is None:
            state=dict(samples=[],requests=[],permissions=0,actual_s=0.,rung=0,
                engaged=False,context=None,window_at=None,backoff_until=0.,status='ordinary')
            m.mist_indicated_feedback=state
        startup_ready=self._mist_native_thermal_startup()
        startup_scope=getattr(self,'mist_native_thermal_startup_scope',None)
        if (state.get('engagement_origin')=='native_thermal_startup'
                and (not startup_ready or state.get('startup_scope')!=startup_scope)):
            # Revoke only future engineering allocations. The native deadline,
            # old requests, rolling exposure and every pending term stay owned.
            state.update(engaged=False,rung=0,window_at=None,engagement_origin=None,
                maintenance_duty=0.,centering_bias_rh=0.)
        for r in state['requests']:
            start=r.get('enabled_at');end=r.get('off_at',now)
            if start is not None:
                value=sum(max(0.,min(b,end)-max(a,start))*p for a,b,d,p,g in m.history if d==1 and p>0.)
                state['actual_s']+=max(0.,value-r.get('actual_s',0.))
                r['actual_s']=max(value,r.get('actual_s',0.))
            elif (r.get('off_at') is None and now-r['reserved_at']>self._mist_startup_grace_s()+1.
                    and not self.direction and m.last_observation is not None
                    and 0.<=now-m.last_observation[0]<=3. and m.last_observation[1]==0):
                r['off_at']=now;r['canceled_known_off_at']=now
        state['requests']=[r for r in state['requests'] if r.get('off_at') is None or now-r['off_at']<=900.]
        if not self._mist_indicated_observe(now,pv,allowed,mode):return None
        if (startup_ready and not state['engaged'] and warranted
                and not m.mist_prediction_confident(m.fits.get(1))):
            # Explicit ordinary-feedback policy: the first bounded quantum may
            # use the existing engineering wetting allowance without claiming
            # that the inherited worst-case endpoint envelope has disappeared.
            state.update(engaged=True,rung=0,window_at=now,
                engagement_origin='native_thermal_startup',startup_scope=startup_scope)
        samples=state['samples'];window_at=state['window_at']
        self._mist_indicated_far_ramp(now,pv,target,state)
        window=[r for r in samples if r[0]>=max(now-180.,window_at or now-180.)]
        if window and now-window[0][0]>=177.5:
            first=[r[1] for r in window if r[0]<=window[0][0]+30.]
            last=[r[1] for r in window if r[0]>=now-30.]
            motion=sum(last)/len(last)-sum(first)/len(first)
            powered=sum(max(0.,min(b,now-30.)-max(a,window[0][0]))*p
                for a,b,d,p,g in m.history if d==1 and p>0.)
            stable=max(r[2] for r in window)-min(r[2] for r in window)<=4.+1e-9
            observed=all(0.<b[0]-a[0]<=10. for a,b in zip(window,window[1:]))
            desired_motion=max(.5,min(3.,.2*max(0.,target-pv)))
            quantum=self._mist_quantum_s();waveform=self._mist_mode_for_dose(quantum)
            completed=any(r.get('complete') and r.get('planned_s')==quantum and r.get('mode')==waveform
                and tuple(r.get('context',()))==self._mist_timing_context(waveform)
                and r.get('completion_provenance') in ('verified_SHORT_deadline_receipt','verified_TIMED_LONG_deadline_receipt')
                and r.get('first_positive_at') is not None and r.get('off_at') is not None
                and window[0][0]<=r['first_positive_at']<r['off_at']<=now-30.
                and r.get('observed_positive_s',0.)>=quantum
                for r in getattr(m,'mist_request_execution_records',[]))
            powered_evidence=powered>=max(.5,2.*quantum) or completed
            window_deficit=target-sum(r[1] for r in window)/len(window)
            weak=stable and observed and powered_evidence and motion<desired_motion and target-pv>1.
            if weak:
                duty=powered/max(1.,now-30.-window[0][0])
                if not state['engaged']:
                    state['rung']=next((i for i,d in enumerate((.0125,.025,.05,.1,.2)) if d>1.25*duty),4)
                    state['engaged']=True
                elif (state['rung']<4
                        and now-state.get('far_ramp_last_step_at',float('-inf'))>=90.):
                    # Persistent far undershoot with nonpositive measured
                    # progress needs correction, not a twelve-minute ladder.
                    step=2 if window_deficit>5. and motion<=0. else 1
                    state['rung']=min(4,state['rung']+step)
                    state['far_ramp_last_step_at']=now
                # At the last rung, weak far progress keeps the original
                # finite tracking allowance; it does not manufacture a pause.
            # Signed window-mean error remains meaningful even when one pulse
            # produces a positive short slope. This bounded integral cannot
            # wind up beyond the original twenty-percent tracking allowance.
            if (stable and observed and powered_evidence and state['engaged'] and state['rung']==4
                    and .5<window_deficit<=5. and max(r[1] for r in window)<target+.5):
                proportional=.2*min(1.,max(.1,(target-pv)/5.))
                state['maintenance_duty']=min(.2,max(proportional,state['maintenance_duty'])+.0125)
            if (stable and observed and powered_evidence and max(r[1] for r in window)>=target+.5):
                state['maintenance_duty']=max(0.,state['maintenance_duty']-.0125)
            # One signed-mean integrator changes only engineering braking,
            # never the reported PV/target or physical input price. Half of a
            # persistent window error is corrected per window, with antiwindup.
            if (stable and observed and (powered_evidence or window_deficit<-.25)
                    and state['engaged'] and state['rung']==4 and abs(window_deficit)>.25 and window_deficit<=5.):
                bias=state['centering_bias_rh']
                if window_deficit<0.:
                    state['centering_bias_rh']=max(0.,bias+.5*window_deficit)
                else:
                    # Forecast braking is not physical actuator saturation.
                    # Extend only by this actual window's requested correction,
                    # and only when a FULL next bounded dose is really funded.
                    dose=max(self._mist_quantum_s(),.75)
                    budget=self._mist_indicated_wetting(now,state,dose)
                    duty=min(.2,max(.2*min(1.,max(.1,(target-pv)/5.)),state['maintenance_duty']))
                    if (budget is not None and budget[2]+budget[1]<=900.*duty
                            and self._mist_mode_for_dose(dose)!='NORMAL'
                            and now>=state['backoff_until'] and not getattr(self,'mist_failed_power_attempts',0)):
                        next_bias=bias+.5*window_deficit
                        state['centering_bias_rh']=max(0.,min(5.,next_bias))
            state['window_at']=now
        if not state['engaged']:return None
        if pv>target+DRY_START_BAND_RH:return None  # Genuine opposite correction remains ordinary.
        self.mist_current_fit=False;self.mist_selected_predictor=None;self.mist_continue_allowed=False
        self.mist_admission_plan=None
        rate=max(0.,m.local_rate(now,30.) or 0.,m.local_rate(now,60.) or 0.)
        brake=self._mist_indicated_brake(now,pv,target,rate)
        # The learned mean-error demand is independent of the ordinary PI's
        # instantaneous credit, within the SAME accepted engineering brake.
        bias=state.get('centering_bias_rh',0.)
        warranted=bool(warranted or bias>0. and pv<target-.5+min(.75,bias))
        if not warranted or brake or now<state['backoff_until']:
            state['status']='coast' if brake else 'weak_response_observe'
            if not active:return 0.
            return 0.  # OFF is never delayed for a sampling or evidence window.
        if active:
            if not self._mist_indicated_active():return None
            r=state['requests'][-1];dose=r['dose_s'];execution_mode=r['mode']
        else:
            if any(r.get('off_at') is None for r in state['requests']):return 0.
            native_wetting=getattr(self,'mist_native_wetting_s',None)
            if (isinstance(native_wetting,bool) or not isinstance(native_wetting,(int,float))
                    or not math.isfinite(native_wetting) or native_wetting<0.):
                state['status']='native_wetting_observe';return 0.
            rung=state['rung'];duty=(.0125,.025,.05,.1,.2)[rung]
            duty*=min(1.,max(.1,(target-pv)/5.))
            duty=min(.2,max(duty,state['maintenance_duty']))
            # Density is first; amplitude changes only after further genuinely
            # weak-response windows, with no quarter-proof scaling.
            dose=max(self._mist_quantum_s(),(.25,.25,.25,.5,.75)[rung])
            execution_mode=self._mist_mode_for_dose(dose)
            if execution_mode=='NORMAL':return 0.  # Only native bounded deadlines.
            reserve,exposure,used=self._mist_indicated_wetting(now,state,dose)
            state.update(rolling_exposure=used,wetting_limit_s=900.*duty)
            # Reservations cover FULL original onset/OFF exposure, even if the
            # subsequent actual pulse is shorter. All old roles spend this pool.
            if used+exposure>900.*duty:return 0.
            last=max([r.get('off_at',r['reserved_at']) for r in state['requests']]+[float('-inf')])
            period=exposure/duty
            if now-last<max(self.minimum_off_s(1),period-dose):return 0.
            state['candidate']=dict(dose_s=dose,mode=execution_mode,context=self._mist_timing_context(execution_mode),
                exposure=exposure,reserve_s=reserve,duty=duty,rung=rung)
        self.mist_current_fit=False;self.mist_selected_predictor=None;self.mist_continue_allowed=False
        self.mist_selected_execution_mode=execution_mode;self.mist_requested_execution_mode=execution_mode
        self.mist_headroom_blocked=False;self.mist_unknown_blocked=False;self.mist_resource_exhausted=False
        self.mist_admission_plan=dict(at=now,pv=pv,target=target,generation=m.generation,
            dose_s=dose,mode=execution_mode,context=self._mist_timing_context(execution_mode),indicated_feedback=True)
        state['status']='indicated_tracking'
        return dose

    def _reserve_mist_indicated(self,now,pv,target):
        state=self.response_model.mist_indicated_feedback;c=state['candidate']
        state['permissions']+=1
        state['requests'].append(dict(c,reserved_at=now,pv=pv,target=target,
            generation=self.response_model.generation,enabled_at=None,actual_s=0.))

    def indicated_feedback_admission(self,now,pv,target):
        """Primitive engineering-role binding, never fit or physical proof."""
        if not self._mist_indicated_plan_matches(now,pv,target):return None
        s=getattr(self.response_model,'mist_indicated_feedback',None)
        if not isinstance(s,dict) or not s['requests']:return None
        p=self.mist_admission_plan;r=s['requests'][-1]
        if (r.get('off_at') is not None or r['generation']!=p['generation'] or r['target']!=target
                or r['dose_s']!=p['dose_s'] or r['mode']!=p['mode'] or r['context']!=p['context']
                or not (r['reserved_at']==now or self._mist_indicated_active())
                or not math.isfinite(r['exposure']) or r['exposure']<r['dose_s']):return None
        return dict(role='INDICATED_FEEDBACK_ENGINEERING_V1',at=now,pv=pv,target=target,
            generation=p['generation'],mode=p['mode'],q=self._mist_quantum_s(),dose_s=p['dose_s'],
            exposure=r['exposure'],context=p['context'],permission_id=s['permissions'])

    def _known_mist_dose(self,now,pv,target,effort,predicted,fit,active,dt,*,warranted=False):
        self._mist_sync_short_onsets(now)
        self.mist_headroom_blocked=False;self.mist_current_fit=False;self.mist_continue_allowed=False
        self.mist_admission_plan=None;self.response_model.mist_shape_unconfirmed=False
        self.mist_planner_trace=dict(at=now,status='no_usable_fit',rows=[],selected=None)
        if (fit is None or fit.get('reference_transfer') or fit.get('validation_kind')!='chronological_heldout'):
            return None
        model=self.response_model;context=(self._mist_quantum_s(),self._mist_startup_grace_s())
        temperature=model.environment_samples[-1][1] if model.environment_samples else None
        candidates=[]
        for candidate in [fit]+list(getattr(model,'mist_response_candidates',[])):
            if (candidate not in candidates and model.mist_prediction_confident(candidate)
                    and (candidate is fit or temperature is not None
                         and abs(temperature-candidate.get('temperature_reference',temperature))<=candidate.get('temperature_scope_c',2.))
                    and (candidate is fit or model._mist_predictors_compatible(candidate,fit))):
                candidates.append(candidate)
        if not candidates:
            self.mist_planner_trace['status']='no_confident_candidate'
            model.ensure_mist_verification(now,fit)
            model.mist_shape_unconfirmed=model.qualified_mist_request_s(fit) is None
            return None
        if active and getattr(model,'mist_active_request',None) is None:
            if self.last_transition is not None and getattr(self,'mist_active_dose_s',None) is not None:
                model.mist_active_request=(self.last_transition,self.mist_active_dose_s,model.generation)
        active_mode=(getattr(self,'mist_active_execution_mode',None) or ('NORMAL' if getattr(self,'mist_active_dose_s',0.)>=1. else 'SHORT')) if active else None
        latched=getattr(self,'mist_active_predictor',None) if active else None
        if latched is not None:
            candidates=[c for c in candidates if model._mist_fit_identity(c)==model._mist_fit_identity(latched)]
        modes=[active_mode] if active else ((['SHORT'] if context[0]<1. else [])+(['TIMED_LONG'] if self._mist_timed_capability() else [])+['NORMAL'])
        plans=[];minimum_repeats=[];sizing_wait=False;trace_rows=self.mist_planner_trace['rows']
        for candidate in candidates:
            gain=candidate['gain'];upper=gain+2.*candidate.get('gain_standard_error',0.)
            if upper<=0.:continue
            duty=self._clamp(max(0.,effort),0.,.95)
            net=model._mist_current_net_proof(now,candidate)
            if pv<=target:
                loss=(net['rate_upper_per_s'] if net else candidate['drift_per_s']
                      if candidate.get('passive_drift_confirmed') and not candidate.get('mist_net_untrusted') else 0.)
                duty=max(duty,self._clamp(-loss/gain,0.,.95))
            gaps=[];last_end=None
            for a,b,d,p,g in model.history:
                if b<now-300. or d!=1 or p<=0. or g!=model.generation:continue
                if last_end is not None and a-last_end>=self.minimum_off_s(1):gaps.append(a-last_end)
                last_end=b
            off=max(self.minimum_off_s(1),min(gaps[-6:]) if gaps else self.minimum_off_s(1))
            needed=off*duty/max(.05,1.-duty)
            # Soft nominal sizing uses this candidate's finite, current NET
            # forecast, which already includes its pending water and load.
            # Safety still prices the whole mode reserve independently once.
            sizing_cap=None
            if net is not None:
                own_forecast=model.forecast(now,pv,1,model_override=candidate)
                if own_forecast is not None and math.isfinite(own_forecast):
                    sizing_cap=max(0.,target-own_forecast)/gain
                    needed=min(needed,sizing_cap)
            uncertainty=max(.1,2.*candidate.get('rmse',0.),2.*candidate.get('validation_rmse',0.))
            rise=model.mist_positive_rise_bound(now,pv,candidate)
            headroom=target+self.tuning.overshoot_limit-pv-uncertainty-rise
            envelope=model.mist_admission_envelope(now,candidate)
            for mode in modes:
                mode_context=self._mist_timing_context(mode)
                domain=model.mist_execution_domain(candidate,mode,mode_context)
                limit=domain['input_upper_s'] if domain else model.mist_input_authority(candidate)
                qualified=domain['minimum_request_s'] if domain else model.qualified_mist_request_s(candidate)
                if qualified is None:continue
                reserve=(self._mist_timed_reserve_s(not active) if mode=='TIMED_LONG' else
                         self._mist_short_full_reserve(not active or getattr(self,'mist_power_started_at',None) is None,fit=candidate) if mode=='SHORT' else
                         max(1.,getattr(self,'mist_normal_feedback_gap_s',1.))+max(0.,getattr(self,'mist_off_delay_s',0.))
                         if active and getattr(self,'mist_power_started_at',None) is not None else self._mist_normal_reserve_s())
                full_limit=limit
                if active:
                    enabled=self.last_transition if self.last_transition is not None else now
                    snapshots=[r for r in getattr(model,'mist_commitments',[]) if r['enabled_at']==enabled
                               and tuple(r['fit_identity'])==model._mist_fit_identity(candidate)]
                    if snapshots:full_limit=snapshots[-1]['input_limit_s']
                    used=sum(max(0.,min(b,now)-max(a,enabled))*p for a,b,d,p,g in model.history if d==1)
                    used+=sum(r['seconds_upper']*r.get('fraction',1.) for r in getattr(model,'mist_normal_onset_uncertainty',[]) if r['enabled_at']==enabled)
                    limit=max(0.,full_limit-used)
                    cost=model.mist_admission_cost(envelope,candidate,reserve,limit)
                    if cost>headroom:continue
                    nominal=getattr(self,'mist_active_dose_s',None) or max(context[0],min(10.,needed))
                    if sizing_cap is not None:
                        first=getattr(self,'mist_power_started_at',None)
                        elapsed=max(0.,now-first) if first is not None else 0.
                        nominal=elapsed+sizing_cap
                        if mode!='NORMAL' and getattr(self,'mist_active_dose_s',None) is not None:
                            nominal=min(nominal,self.mist_active_dose_s)
                else:
                    minimum=max(context[0],qualified,1. if mode in ('NORMAL','TIMED_LONG') else 0.)
                    maximum=self._mist_timed_capability()['max_s'] if mode=='TIMED_LONG' else 10. if mode=='NORMAL' else .999
                    if minimum>maximum:continue
                    row=None
                    if candidate is fit:
                        # Trace only: values this branch already computed; None stays "not computed".
                        row=dict(mode=mode,minimum=minimum,reserve=reserve,limit=limit,own=domain is not None,
                            demonstrated=False,unknown=envelope['unknown'],known=envelope['known_mass'],cost=None,new_cost=None,
                            headroom=headroom,uncertainty=uncertainty,rise=rise,net=net is not None,F0=None,preview=None,outcome='sizing_wait')
                        trace_rows.append(row)
                    if sizing_cap is not None and sizing_cap<minimum:
                        sizing_wait=True
                        continue
                    minimum_cost=model.mist_admission_cost(envelope,candidate,minimum+reserve,limit)
                    demonstrated=bool(candidate is fit and warranted and domain is not None
                            and any(r.get('generation')==model.generation
                                and r.get('planned_s')==minimum
                                and r.get('executed_request_s')==minimum
                                and r.get('observed_positive_s',0.)>0.
                                and r.get('completion_provenance')==
                                    ('verified_SHORT_deadline_receipt' if mode=='SHORT' else
                                     'verified_TIMED_LONG_deadline_receipt' if mode=='TIMED_LONG' else
                                     'ordinary_feedback_OFF_after_request')
                                for r in domain['requests']))
                    if row:row.update(cost=minimum_cost,demonstrated=demonstrated,outcome='ordinary',
                        new_cost=minimum_cost-envelope['unknown']-envelope['known_mass'] if net is None else None)
                    if minimum_cost>headroom:
                        within=minimum+reserve<=limit
                        # Only the own proven quarter may exceed L here: its prefix keeps this
                        # L, its excess stays in the generic cost, and it stays unsupported.
                        composed=mode=='SHORT' and demonstrated and not within
                        if row:row['outcome']=('not_warranted' if not warranted else 'net_present' if net is not None
                            else 'no_own_domain' if domain is None else 'center_pending' if within or composed
                            else 'excess_other_mode' if demonstrated else 'excess_no_own_min')
                        if (warranted and net is None and domain is not None
                                and (within or composed)):
                            pending=model.pending_effect(now,only_direction=1,for_prediction=True,
                                positive_model_override=candidate)
                            without_new=pv+max(0.,pending)+rise
                            # Unproven timing excess never gets this kernel's mean: past
                            # L it previews at the same generic upper the cost charges.
                            span=minimum+reserve
                            preview=(gain*span if within else gain*min(span,limit)
                                +model.mist_uncertain_gain_upper(candidate)*max(0.,span-limit))
                            if row:
                                row.update(F0=without_new,preview=preview,outcome=('center_F0_at_target' if without_new>=target
                                    else 'center_not_closer' if abs(without_new+preview-target)>=abs(without_new-target)
                                    else 'center_cost' if minimum_cost>target+2.5-pv-uncertainty-rise else 'center'))
                            if (without_new<target
                                    and abs(without_new+preview-target)<abs(without_new-target)
                                    and minimum_cost<=target+2.5-pv-uncertainty-rise):
                                # A qualified finite quantum may be closer than
                                # OFF. This is a precision band, not new proof
                                # or negative-loss credit for unknown water.
                                (plans if within else minimum_repeats).append(dict(candidate=candidate,mode=mode,needed=needed,
                                    headroom=headroom,uncertainty=uncertainty,limit=full_limit,
                                    duty=duty,off=off,qualified=qualified,context=mode_context,
                                    sizing_continue=True,dose=minimum,cost=minimum_cost,
                                    supported=within,centered_minimum=True,allowed_upper=2.5,
                                    minimum_s=minimum))
                        continue
                    wanted=max(minimum,min(maximum,needed))
                    if model.mist_admission_cost(envelope,candidate,wanted+reserve,limit)<=headroom:nominal=wanted
                    else:
                        lo,hi=minimum,wanted
                        for i in range(16):
                            mid=(lo+hi)/2.
                            if model.mist_admission_cost(envelope,candidate,mid+reserve,limit)<=headroom:lo=mid
                            else:hi=mid
                        nominal=lo
                    cost=model.mist_admission_cost(envelope,candidate,nominal+reserve,limit)
                common=dict(candidate=candidate,mode=mode,needed=needed,headroom=headroom,
                    uncertainty=uncertainty,limit=full_limit,duty=duty,off=off,qualified=qualified,context=mode_context,
                    sizing_continue=sizing_cap is None or sizing_cap>0.,
                    centered_minimum=False,allowed_upper=self.tuning.overshoot_limit,minimum_s=None)
                if not active:
                    # Repeat only a genuinely demonstrated current nominal MIN,
                    # never a larger command or a newly enlarged execution L.
                    # Its full timing excess remains generically priced above.
                    if demonstrated:
                        minimum_repeats.append(dict(common,dose=minimum,cost=minimum_cost,
                            supported=minimum+reserve<=limit+1e-9))
                    supported=min(wanted,maximum,max(0.,limit-reserve))
                    if supported>=minimum:
                        supported_cost=model.mist_admission_cost(envelope,candidate,supported+reserve,limit)
                        if supported_cost<=headroom:
                            plans.append(dict(common,dose=supported,cost=supported_cost,supported=True))
                plans.append(dict(common,dose=nominal,cost=cost,
                    supported=bool(not active and nominal+reserve<=limit+1e-9)))
        outstanding=model.mist_unvalidated_input_pending(now,fit) if not active else None
        self.mist_outstanding_unvalidated_input=outstanding
        # Zero old U changes the water still owed, not this fit's own domain: a
        # demonstrated current MIN never buys an unproven longer mode merely because
        # PI demand saturated. Same L, minimum and full cost as the old-U repeat.
        if outstanding or minimum_repeats:plans=[p for p in plans if p['supported']]+minimum_repeats
        ordinary=[p for p in plans if not p['centered_minimum']]
        if ordinary:plans=ordinary
        if not plans:
            self.mist_headroom_blocked=True;model.mist_shape_unconfirmed=not sizing_wait
            self.mist_planner_trace['status']='blocked'
            return None
        cap=self._mist_timed_capability()
        if cap and not active:
            continuous=[p for p in plans if p['mode']=='NORMAL'
                        and p['dose']>=cap['max_s'] and p['needed']>cap['max_s']]
            if continuous:plans=continuous
            elif any(p['mode']=='TIMED_LONG' for p in plans):
                plans=[p for p in plans if p['mode']!='NORMAL']
        selected=min(plans,key=lambda p:(abs(p['dose']-p['needed']),p['cost'],p['candidate'].get('validation_rmse',1.)))
        candidate=selected['candidate'];self.mist_current_fit=True;self.mist_continue_allowed=selected['sizing_continue']
        self.mist_selected_predictor=candidate;self.mist_selected_execution_limit=selected['limit']
        self.mist_selected_execution_minimum=selected['qualified'];self.mist_selected_execution_mode=selected['mode']
        self.mist_selected_execution_context=selected['context']
        self.mist_needed_duty,self.mist_actual_off_s=selected['duty'],selected['off']
        self.mist_active_shape_unconfirmed=False if active else getattr(self,'mist_active_shape_unconfirmed',False)
        self.mist_admission_plan=dict(at=now,pv=pv,target=target,generation=model.generation,context=selected['context'],
            fit_identity=model._mist_fit_identity(candidate),mode=selected['mode'],dose_s=selected['dose'],
            cost=selected['cost'],uncertainty=selected['uncertainty'],
            centered_minimum=selected['centered_minimum'],allowed_upper=selected['allowed_upper'],
            minimum_s=selected['minimum_s'])
        self.mist_planner_trace.update(status='active' if active else 'selected',selected=dict(mode=selected['mode'],
            dose=selected['dose'],cost=selected['cost'],supported=selected['supported']))
        return selected['dose']

    def _mist_observation_warning(self,now,pv,target,prefix):
        """OBS-RAW1: stored outcomes only; no allocation or model evaluation."""
        m=self.response_model
        def finite(v):return isinstance(v,(int,float)) and not isinstance(v,bool) and math.isfinite(v)
        def num(v):return format(v,'.5g') if finite(v) else '?'
        def ident(v):return repr(v) if finite(v) else '?'
        def flag(v):return str(int(v)) if isinstance(v,bool) else '?'
        def seq(v):return v if isinstance(v,(list,tuple)) else []
        def call(fn,*args):
            try:return fn(*args)
            except Exception:return None
        def ids(v):return '('+','.join(ident(x) for x in seq(v))+')'
        def context(v):return '('+','.join(num(x) if finite(x) else str(x) if isinstance(x,str) and len(x)<=24 else '?' for x in seq(v))+')'
        fit=m.fits.get(1) if isinstance(m.fits,dict) else None
        fit=fit if isinstance(fit,dict) else None
        fid=call(m._mist_fit_identity,fit) if fit else None
        cf=call(m.mist_prediction_confident,fit)
        temperature=m.environment_samples[-1][1] if m.environment_samples else None
        q=call(self._mist_quantum_s);reserve=self.diagnostics.get('mist_latency_margin_s')
        ctx=call(self._mist_timing_context,'SHORT')
        # Reporting only: reproduce the existing ENV90 readiness predicates on
        # stored samples. cg below is the model generation, not compensation.
        env=seq(m.environment_samples)
        malformed=sum(not isinstance(x,(list,tuple)) or len(x)!=2 or not finite(x[0]) for x in env)
        timed=[x for x in env if isinstance(x,(list,tuple)) and len(x)==2 and finite(x[0])]
        points=[x for x in timed if finite(now) and 0.<=now-x[0]<=90.]
        gaps=[b[0]-a[0] for a,b in zip(points,points[1:])]
        span=points[-1][0]-points[0][0] if points else None
        age=now-points[-1][0] if points else None
        latest_age=now-timed[-1][0] if timed and finite(now) else None
        values=[x[1] for x in points if finite(x[1])]
        low=min(values) if values else None;high=max(values) if values else None
        reason=('malformed' if malformed or not finite(now) else 'empty' if not points
            else 'stale' if age>3. else 'invalid_T' if len(values)!=len(points) or low<0. or high>200.
            else 'order' if any(g<=0. for g in gaps) else 'gap' if any(g>3. for g in gaps)
            else 'count' if len(points)<20 else 'span' if span<45. else 'range' if high-low>10. else 'ready')
        env_token=('ENV90=c'+str(int(reason=='ready'))+'/n'+str(len(points))+'/s'+num(span)
            +'/age'+num(age)+'/last'+num(latest_age)+'/gap'+num(max(gaps) if gaps else None)
            +'/T'+num(low)+':'+num(high)+'/'+reason+'/all'+str(len(env))
            +'/future'+str(sum(finite(now) and x[0]>now for x in timed)))
        tokens=['OBS-RAW1','now='+ident(now),'cg='+num(m.generation),env_token,'pv/T/H='+num(pv)+'/'+num(temperature)+'/'+num(target),
            'g/f='+num(fit.get('gain') if fit else None)+'/'+ident(fit.get('fitted_at') if fit else None),
            'cf/ut='+flag(cf)+'/'+flag(call(m._fit_untrusted,fit)),
            'q/rS/sum='+num(q)+'/'+num(reserve)+'/'+num(q+reserve if finite(q) and finite(reserve) else None),
            'b='+flag(bool(getattr(self,'mist_headroom_blocked',False)))+flag(bool(getattr(self,'mist_unknown_blocked',False)))]
        iff=getattr(m,'mist_indicated_feedback',None);iff=iff if isinstance(iff,dict) else {}
        ip=[x for x in seq(iff.get('samples')) if isinstance(x,(list,tuple)) and len(x)==3
            and all(finite(v) for v in x) and 0.<=now-x[0]<=180.]
        iw=[x for x in ip if x[0]>=max(now-180.,iff.get('window_at') or now-180.)]
        ig=[b[0]-a[0] for a,b in zip(ip,ip[1:])]
        first=[x[1] for x in ip if x[0]<=ip[0][0]+30.] if ip else []
        last=[x[1] for x in ip if x[0]>=now-30.]
        motion=sum(last)/len(last)-sum(first)/len(first) if first and last else None
        powered=sum(max(0.,min(b,now-30.)-max(a,ip[0][0]))*p
            for a,b,d,p,g in m.history if d==1 and p>0.) if ip else 0.
        complete=sum(bool(r.get('complete') and r.get('planned_s')==q
            and r.get('mode')==call(self._mist_mode_for_dose,q)
            and tuple(seq(r.get('context')))==ctx
            and r.get('completion_provenance') in ('verified_SHORT_deadline_receipt','verified_TIMED_LONG_deadline_receipt')
            and finite(r.get('first_positive_at')) and finite(r.get('off_at')) and ip
            and ip[0][0]<=r['first_positive_at']<r['off_at']<=now-30.
            and finite(r.get('observed_positive_s')) and r['observed_positive_s']>=q)
            for r in seq(getattr(m,'mist_request_execution_records',[])) if isinstance(r,dict)) if finite(q) else 0
        rates=[]
        for span_s in (30.,60.):
            rp=[(t,v) for t,v in m.motion_samples if now-t<=span_s]
            rate=None
            if len(rp)>=12 and rp[-1][0]-rp[0][0]>=span_s*.6:
                mt=sum(t for t,v in rp)/len(rp);mv=sum(v for t,v in rp)/len(rp)
                den=sum((t-mt)**2 for t,v in rp)
                rate=sum((t-mt)*(v-mv) for t,v in rp)/den if den else None
            rates.append(rate)
        rate=max([0.]+[x for x in rates if finite(x)])
        brake=pv>=target-.5 or pv+rate*90.>=target-.25
        ic=iff.get('candidate');ic=ic if isinstance(ic,dict) else {}
        rows=[r for r in seq(iff.get('requests')) if isinstance(r,dict)]
        tokens.append('IFF=e'+flag(iff.get('engaged'))+'/r'+num(iff.get('rung'))
            +'/md'+num(iff.get('maintenance_duty'))+'/cb'+num(iff.get('centering_bias_rh'))+'/cs'+num(iff.get('coast_scale'))+'/ce'+str(len(seq(iff.get('coast_evidence'))))
            +'/st'+str(iff.get('status','?'))[:28]+'/a'+flag(self.diagnostics.get('effective_identification_allowed'))
            +'/mode?/pair'+(flag(self.diagnostics['feedback_basis']=='pair_mean') if 'feedback_basis' in self.diagnostics else '?')
            +'/cap'+flag(call(self._mist_timed_capability) is not None)+'/env'+str(int(reason=='ready'))
            +'/fail'+num(getattr(self,'mist_failed_power_attempts',0))+'/ctx'+context(iff.get('context'))
            +'/wage'+num(now-iff['window_at'] if finite(iff.get('window_at')) else None)
            +'/n'+str(len(ip))+'/s'+num(ip[-1][0]-ip[0][0] if ip else None)
            +'/age'+num(now-ip[-1][0] if ip else None)+'/gap'+num(max(ig) if ig else None)
            +'/Ts'+num(max(x[2] for x in ip)-min(x[2] for x in ip) if ip else None)
            +'/wn'+str(len(iw))+'/ws'+num(iw[-1][0]-iw[0][0] if iw else None)
            +'/dh'+num(motion)+'/pow'+num(powered)+'/cq'+str(complete)
            +'/nw'+num(getattr(self,'mist_native_wetting_s',None))+'/used'+num(iff.get('rolling_exposure'))
            +'/lim'+num(iff.get('wetting_limit_s'))+'/bo'+num(max(0.,iff['backoff_until']-now) if finite(iff.get('backoff_until')) else None)
            +'/r30:60='+num(rates[0])+':'+num(rates[1])+'/B90'+num(pv+90.*rate)+':'+flag(brake)
            +'/req'+str(len(rows))+':'+str(sum(r.get('off_at') is None for r in rows))
            +'/cand'+num(ic.get('dose_s'))+':'+num(ic.get('exposure'))+':'+num(ic.get('duty')))
        proof=fit.get('mist_execution_proof') if fit else None
        proof=proof if isinstance(proof,dict) else {}
        match=bool(fid is not None and tuple(seq(proof.get('fit_identity')))==fid and proof.get('generation')==m.generation)
        rows=[r for r in seq(proof.get('requests')) if isinstance(r,dict) and r.get('complete') and r.get('mode')=='SHORT'
            and tuple(seq(r.get('context')))==ctx] if match else []
        rows=[r for r in rows if all(finite(r.get(k)) for k in ('planned_s','executed_request_s','timing_bound_s'))]
        if rows:
            tokens.append('S='+flag(cf)+'/M1/min'+num(min(r['planned_s'] for r in rows))+'/L'
                +num(max(r['executed_request_s']+r['timing_bound_s'] for r in rows))+'/tb'+num(max(r['timing_bound_s'] for r in rows)))
        else:tokens.append('S='+flag(cf)+'/M'+str(int(match))+'/?')
        s=getattr(m,'mist_feedback_service',None)
        s=s if isinstance(s,dict) else {}
        records=[r for r in seq(s.get('records')) if isinstance(r,dict)]
        tokens.append('svc='+num(s.get('permissions'))+'/'+num(s.get('actual_s'))+'/inh'+flag(s.get('inhibited'))
            +'/fail'+num(s.get('failed'))+'/inc'+num(s.get('inconclusive')))
        verification=getattr(m,'mist_verification',None)
        if isinstance(verification,dict):tokens.append('v='+num(verification.get('powered_s'))+'/'+num(verification.get('attempts'))+'/'+flag(verification.get('closed')))
        candidate=s.get('candidate');candidate=candidate if isinstance(candidate,dict) else {}
        training=[x.get('record_id') for x in seq(s.get('training')) if isinstance(x,dict)]
        validation=seq(s.get('validation'));frozen=candidate.get('frozen_at')
        tokens.append('C@'+ident(frozen)+'/bad'+flag(s.get('candidate_failed'))+'/TR#'+str(len(training))+ids(training[-2:])+'/V#'+str(len(validation))+ids(validation[-2:]))
        anchor=s.get('context_anchor');anchor=seq(anchor)
        def samples(r):
            raw=seq(r.get('samples'));valid=[x for x in raw if isinstance(x,(tuple,list)) and len(x)>=4
                and all(finite(v) for v in x[:3]) and isinstance(x[3],bool)]
            return valid,len(valid)==len(raw)
        def clean(r):
            physical=seq(r.get('physical_context'));first=r.get('first_positive_at')
            points,valid=samples(r)
            points=[x for x in points if finite(first) and first-60.<=x[0]<=first+270.]
            return bool(valid and all(r.get(key) is True for key in ('closed','whole','verified','full_mv'))
                and r.get('response_variant_count')==7 and r.get('dose_s')==q and finite(r.get('actual_s')) and r['actual_s']>0.
                and tuple(seq(r.get('context')))==ctx and len(physical)>=2 and len(anchor)>=2
                and all(finite(x) for x in list(physical[:2])+list(anchor[:2])) and abs(physical[0]-anchor[0])<=1.
                and abs(physical[1]-anchor[1])<=10. and points and all(x[3] for x in points)
                and finite(temperature) and max(abs(x[2]-temperature) for x in points)<=1.)
        cleans=[r for r in records if clean(r)];byid={r.get('reserved_at'):r for r in cleans}
        trids=seq(candidate.get('training_ids'))
        opportunity=None;future=[]
        if (finite(frozen) and frozen<=now and len(training)==2 and len(trids)==2 and all(finite(x) for x in training+list(trids)) and set(training)==set(trids)
                and len(set(trids))==2 and all(x in byid for x in trids) and candidate.get('timing_policy')=='paid-timing-v1'
                and tuple(seq(candidate.get('context')))==ctx and all(byid[x]['first_positive_at']+270.<=frozen+1e-9 for x in trids)):
            future=[]
            for r in cleans:
                cover=r.get('timing_excess_coverage');cover=cover if isinstance(cover,dict) else {}
                if (finite(r.get('reserved_at')) and r['reserved_at']>frozen and cover.get('frozen_at')==frozen
                        and cover.get('reference_span')==candidate.get('actual_span')
                        and cover.get('reserved_exposure')==r.get('exposure') and tuple(seq(cover.get('context')))==ctx):future.append(r['reserved_at'])
            opportunity=len(set(future))
        larger=[r['reserved_at'] for r in records if finite(r.get('reserved_at')) and finite(r.get('actual_s')) and r['actual_s']>0.
            and finite(r.get('dose_s')) and finite(q) and r['dose_s']>q]
        last_large=max(larger) if larger else None
        renewed=any(finite(r.get('reserved_at')) and (last_large is None or r['reserved_at']>last_large) for r in cleans)
        tokens.append('opp='+num(opportunity)+'/IDs'+ids(future[-2:])+'/clean'+str(len(cleans))+'/lg@'+ident(last_large)+'/newMIN'+flag(renewed))
        for index,r in enumerate(records[-2:]):
            first=r.get('first_positive_at');off=r.get('off_at');points,valid=samples(r)
            baseline=[x for x in points if finite(first) and first-60.<=x[0]<first]
            post=[x for x in points if finite(first) and first+20.<=x[0]<=first+270.]
            allowed=(all(x[3] for x in baseline+post) if baseline and post and valid else None)
            values=[x for x in points if finite(first) and first<=x[0]<=first+270.]
            tspan=(max(x[2] for x in baseline+values)-min(x[2] for x in baseline+values) if baseline and values and valid else None)
            cls=r.get('classification');cls=cls if cls in ('progress','maintained','failed','inconclusive') else '?'
            span=off-first if finite(first) and finite(off) else None
            tests=[r.get('whole'),r.get('dose_s')==r.get('quantum') if finite(r.get('dose_s')) and finite(r.get('quantum')) else None,
                r.get('verified'),r.get('full_mv'),r.get('response_variant_count')==7 if finite(r.get('response_variant_count')) else None,
                cls in ('progress','maintained') if cls!='?' else None,span>0. if finite(span) else None,
                len(baseline)>=8 and len(post)>=12 and allowed is True if valid else None,tspan<=1. if finite(tspan) else None]
            failure=''.join(('0' if x else '1') if isinstance(x,bool) else '?' for x in tests)
            tokens.append('R'+str(index)+'='+ident(r.get('reserved_at'))+'/g'+num(r.get('generation'))
                +'/F'+ident(first)+'/O'+ident(off)+'/d-q'+num(r.get('dose_s'))+':'+num(r.get('quantum'))
                +'/ctx'+context(r.get('context'))+'/CWMV'+flag(r.get('closed'))+flag(r.get('whole'))+flag(r.get('verified'))+flag(r.get('full_mv'))
                +'/v'+num(r.get('response_variant_count'))+'/'+cls+'/E'+failure
                +'/w-n-th'+num(r.get('witness'))+':'+num(r.get('noise'))+':'+num(r.get('thermal_allowance'))
                +'/mt-op-ov'+flag(r.get('maintained'))+flag(r.get('opposing_input'))+flag(r.get('monitor_superseded'))
                +'/BPA'+str(len(baseline))+':'+str(len(post))+':'+flag(allowed)+'/Ts'+num(tspan)
                +'/clean'+flag(clean(r)))
            cover=r.get('timing_excess_coverage');cover=cover if isinstance(cover,dict) else {}
            tokens.append('K'+str(index)+'=@'+ident(cover.get('frozen_at'))+'/ref'+num(cover.get('reference_span'))
                +'/res'+num(cover.get('reserved_exposure'))+'/span'+num(span)+'/upper'+num(cover.get('upper_gain'))
                +'/ctx'+context(cover.get('context')))
        head=str(prefix)+' ' if prefix else ''
        text='['
        omitted=0
        for token in tokens:
            if len(head)+len(text)+len(token)+24>1600:
                omitted+=1;continue
            text+=(' ' if len(text)>1 else '')+token
        if omitted:text+=' OMITTOK='+str(omitted)
        return head+text+']'

    def _mist_admission_matches(self,now,pv,target,dose):
        plan=getattr(self,'mist_admission_plan',None);fit=getattr(self,'mist_selected_predictor',None)
        return bool(plan and fit and plan['at']==now and plan['pv']==pv and plan['target']==target
                    and plan['generation']==self.response_model.generation and plan['dose_s']==dose
                    and tuple(plan['context'])==self._mist_timing_context(plan['mode'])
                    and tuple(plan['fit_identity'])==self.response_model._mist_fit_identity(fit)
                    and plan['mode']==(getattr(self,'mist_requested_execution_mode',None) or self._mist_mode_for_dose(dose)))

    def minimum_off_s(self, direction=None):
        direction=direction or self.last_power_direction or self.prior_direction
        if self.kind=='humidity':
            key,default,upper=(('drying_off_s',10.,300.) if direction<0
                else ('humidifying_off_s',5.,120.))
        elif direction>0 and getattr(self,'heating_steady_hold',False):
            key,default,upper='heating_steady_off_s',HEATING_STEADY_OFF_S,60.
        else:return max(MINIMUM_OFF_S,5.)
        value=getattr(self,key,default)
        floor=10. if self.kind=='humidity' and direction<0 else 5.
        if (isinstance(value,bool) or not isinstance(value,(int,float))
                or not math.isfinite(value) or not floor<=value<=upper):value=default
        return max(MINIMUM_OFF_S,floor,value)

    def _heating_steady_feedback(self,now,pv,target,mode):
        """Measured close-target Hold corrections; warmup retains its OFF floor."""
        if self.kind!='temperature' or mode!='hold' or abs(pv-target)>1.5 or abs(self.slope)>.03:
            return False
        points=[(t,v) for t,v in self.response_model.motion_samples if 0.<=now-t<=30.]
        return bool(len(points)>=10 and points[-1][0]-points[0][0]>=20.
            and now-points[-1][0]<=3. and all(0.<b[0]-a[0]<=3. for a,b in zip(points,points[1:]))
            and max(v for t,v in points)-min(v for t,v in points)<=1.5)

    def _preferred_off_s(self, now, pv, target, direction, dwell):
        """Defer a warranted start only while validated local headroom exists.

        This is an optional wear preference, never a periodic ON command. The
        uncertainty is an engineering bound, not a statistical guarantee.
        """
        hard=self.minimum_off_s(direction)
        if not math.isfinite(dwell):return hard
        fit=self.response_model.usable_fit(direction)
        if (fit is None or not fit.get("prediction_validated")
                or fit.get("reference_transfer") or fit.get("prediction_rejected")):
            return hard
        points=[(t,v) for t,v in self.response_model.motion_samples if 0<=now-t<=30.]
        if (len(points)<10 or points[-1][0]-points[0][0]<20.
                or any(b[0]-a[0]>3. for a,b in zip(points,points[1:]))):
            return hard
        budget=.4 if self.kind=="temperature" else .8
        uncertainty=max(.05 if self.kind=="temperature" else .1,
                        fit.get("prediction_error_bound",0.),2.*fit.get("rmse",0.),
                        2.*fit.get("validation_rmse",0.))
        forecast=self.response_model.forecast(now,pv,direction)
        if forecast is None or uncertainty>=budget/2.:
            return hard
        drift=fit["drift_per_s"]
        # Reconsider on every fresh sample, before a new dose would take effect.
        # There is no maximum stable OFF timer and no scheduled forced ON.
        remaining=max(hard,fit["delay_s"]+fit["tau_s"])
        bounds=(pv,forecast,pv+self.slope*remaining,forecast+drift*remaining)
        if max(abs(value-target) for value in bounds)+uncertainty<=budget:
            return max(hard,dwell+hard)
        return hard

    def change_feedback_sensor(self, offset=None):
        """Drop derivatives/integral from a different sensor; retain dwell age."""
        self.last_time = self.last_pv = None
        self.slope = self.integral = self.credit = 0.
        self.output_pending_since = None
        self.response_seen = False
        self.response_samples = 0
        self.response_origin = None
        self.prior_direction = 0
        self.last_reported_direction = 0
        # Output history remains physical history even when feedback changes.
        if self.response_model.pilot is not None:
            if offset is None:
                self.response_model.pilot["identifiable"] = False
            else:
                self.response_model.pilot["start_pv"] += offset
                self.response_model.pilot["samples"] = [(t, value + offset)
                    for t, value in self.response_model.pilot["samples"]]
        self.response_model.motion_samples = []
        self.response_model.dry_validation = []

    def observe_idle(self, now, pv, identification_allowed=True):
        """Track already delivered dose while an omitted group stays disabled."""
        if isinstance(pv, bool) or not isinstance(pv, (int, float)) or not math.isfinite(pv):
            # An omitted group's failed sensor cannot stop the selected group or
            # be fed into a response fit. Output timing remains physical history.
            if self.response_model.pilot is not None:
                self.response_model.pilot["identifiable"] = False
            self.last_time = self.last_pv = None
            self.slope = 0.
            return
        dt = 0. if self.last_time is None else now - self.last_time
        if 0 < dt <= 10:
            bound = .5 if self.kind == "temperature" else 3.
            rate = self._clamp((pv - self.last_pv) / dt, -bound, bound)
            self.slope += -math.expm1(-dt / self.tuning.slope_tau_s) * (rate - self.slope)
        elif dt > 10:
            self.slope = 0.
        self.last_time, self.last_pv = now, pv
        self.response_model.sample(now, pv, 0, 0., identification_allowed)
        indicated=getattr(self.response_model,'mist_indicated_feedback',None)
        if isinstance(indicated,dict) and indicated.get('mode')=='hold':
            # Match step's existing compensated effective allowance. This does
            # not change the model.sample/fitter permission above.
            self._mist_indicated_observe(now,pv,bool(identification_allowed or
                self.response_model.compensation_ready(now)),'hold')

    @staticmethod
    def _clamp(value, lo, hi):
        return max(lo, min(hi, value))

    def step(self, *, now: float, pv: float, target: float,
             active_direction: int = 0, reported_output: float = 0.,
             mode: str = "hold", identification_allowed: bool = True,
             output_block_reason: str | None = None):
        if self.kind=="temperature" and not getattr(self,"heat_policy_revision",0):
            if self.last_time is not None and self.target==target and self.prior_direction>0:
                old=(self._clamp(.12+(target-40.)*.008,.06,.20) if 35.<=target<=45. and getattr(self,"warm_prior_initialized",False) else
                     self._clamp(.55+(target-40.)*.005,0.,.8) if target>=35. else 0.)
                new=self._clamp(.12+(target-40.)*.008,0.,.45)
                self.integral+=old-new
            self.heat_policy_revision=1
        small_cycle_learning = (self.kind == "humidity" and not identification_allowed
                                and self.response_model.quiet_environment(now))
        ramp_learning = (self.kind == "humidity" and not identification_allowed
                         and not small_cycle_learning and self.response_model.compensation_ready(now))
        compensated_learning = small_cycle_learning or ramp_learning
        identification_allowed=bool(identification_allowed or compensated_learning)
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
               for v in (now, pv, target, reported_output)):
            raise ValueError("Control inputs must be finite numbers.")
        if active_direction not in (-1, 0, 1) or mode not in ("single", "hold"):
            raise ValueError("Invalid control direction or mode.")
        if output_block_reason not in (None, "device_ceiling", "not_responding"):
            raise ValueError("Invalid output blocking reason.")
        if self.last_time is not None and now < self.last_time:
            raise ValueError("Control time must be monotonic.")
        tune = self.tuning
        if self.kind=="humidity" and self.last_time is not None and 0.<now-self.last_time<=10.:
            self.mist_normal_feedback_gap_s=max(1.,now-self.last_time)
        if self.kind=="humidity":self.response_model.mist_unknown_quantum_s=self._mist_quantum_s()
        if self.target != target:
            self.reset(preserve_response=True)
            self.target = float(target)
            self.response_model.set_regime(target)
        if self.kind=="temperature":
            self.response_model.unknown_directions.discard(1)
            inherited=self.response_model.pilot
            if (inherited is not None and inherited["direction"]>0
                    and not inherited.get("unsupported")):
                # A supported pre-R23 heating pilot becomes a passive observer.
                # Keep its data/costs and any actual model rejection intact.
                inherited["normal_output_observation"]=True
        dt = 0. if self.last_time is None else now - self.last_time
        gap = dt > 10.
        if dt > 0 and not gap:
            instantaneous = (pv - self.last_pv) / dt
            bound = .5 if self.kind == "temperature" else 3.
            instantaneous = self._clamp(instantaneous, -bound, bound)
            alpha = -math.expm1(-dt / tune.slope_tau_s)
            self.slope += alpha * (instantaneous - self.slope)
        elif gap:
            self.slope = self.credit = 0.
            self.response_seen = False
            self.response_origin = None
            dt = 0.
        self.last_time, self.last_pv = now, pv
        self.response_model.transfer_warm_reference(now,pv,target)
        if self.kind=='humidity':self._mist_sync_short_onsets(now)
        self.response_model.sample(now, pv, active_direction, reported_output, identification_allowed)
        self.heating_steady_hold=self._heating_steady_feedback(now,pv,target,mode)
        if (self.kind=="temperature" and active_direction>0 and reported_output>0
                and getattr(self,"mist_power_started_at",None) is None):
            # Count verified heat power from its first observation, including a
            # long warmup before entering maintenance. Permission is not energy.
            self.mist_power_started_at=now
        if (self.kind=="humidity" and active_direction>0 and reported_output>0
                and getattr(self,"mist_power_started_at",None) is None):
            self.mist_power_started_at=now
            self._record_mist_normal_onset()
        if self.kind=='humidity':self._mist_sync_short_onsets(now)
        self._track_dry_power(now, active_direction, reported_output)
        if identification_allowed:
            self.response_model.adapt_moisture_loss(now,self.slope,dt)
        error = target - pv
        if not self.prior_direction:
            self.prior_direction = 1 if error >= 0 else -1
        sector = active_direction or self.last_power_direction or self.prior_direction
        predicted = pv + self._clamp(self.slope * tune.prediction_s,
                                     -tune.far_band, tune.far_band)
        selected_model_direction = sector
        dry_fit = self.response_model.fits.get(-1)
        observed_drying = (self.kind == "humidity"
                          and self.response_model.drying_feedback_observed(now,pv))
        local_drying = bool(self.kind == "humidity" and dry_fit is not None
                           and self.response_model._fit_untrusted(dry_fit) and sector < 0)
        observed_unmodeled = bool(observed_drying and sector < 0
                                 and self.response_model.usable_fit(-1) is None)
        local_drying = local_drying or observed_unmodeled
        local_rate = self.response_model.local_rate(now) if local_drying else None
        if local_rate is not None:
            predicted = pv + self._clamp(local_rate*30., -tune.far_band, tune.far_band)
        modeled_forecast = self.response_model.forecast(now, pv, selected_model_direction)
        if modeled_forecast is not None:
            predicted = modeled_forecast
        else:
            predicted += self.response_model.pending_effect(now, retired_only=True,for_prediction=True)
        forecast_error = target - predicted
        prior=(self._clamp(.12+(target-40.)*.008,0.,.45)
               if self.kind=="temperature" and self.prior_direction>0 else 0.)
        saturated = abs(error) > tune.far_band
        output_pending = bool(active_direction and reported_output <= 0)
        if output_pending:
            if self.output_pending_since is None:
                self.output_pending_since = now
            self.response_seen = False
        else:
            self.output_pending_since = None
        output_pending_s = 0. if self.output_pending_since is None else now - self.output_pending_since
        if not identification_allowed or gap or output_pending_s >= 5:
            self.response_seen = False
            self.response_origin = None
        if active_direction and reported_output > 0:
            self.last_power_direction, self.last_power_time = active_direction, now
            self.response_samples += 1
            if identification_allowed:
                if self.kind == "temperature":
                    self.response_seen = True
                if self.last_reported_direction != active_direction:
                    self.response_origin = dict(direction=active_direction, pv=pv, time=now,
                                                baseline_rate=self.slope, powered_s=0.)
                if self.response_origin is not None:
                    self.response_origin["powered_s"] += dt * self._clamp(reported_output / 100., 0., 1.)
        self.last_reported_direction = active_direction if active_direction and reported_output > 0 else 0
        origin = self.response_origin
        if origin is not None and identification_allowed and not output_pending:
            elapsed = now - origin["time"]
            response = origin["direction"] * (pv - origin["pv"] - origin["baseline_rate"] * elapsed)
            if 2 <= elapsed <= 120 and response >= .1:
                self.response_seen = True
            if elapsed > 120:
                self.response_origin = None
        pilot_pending = (self.response_model.pilot is not None
                         and not self.response_model.pilot.get("normal_output_observation"))
        gain_direction = sector
        fitted_response = self.response_model.usable_fit(gain_direction)
        reference_prior=bool(fitted_response and fitted_response.get("reference_transfer"))
        if (self.kind=="humidity" and target>=85. and fitted_response is not None
                and fitted_response.get("reference_transfer")):
            maintenance=self._clamp(-fitted_response["drift_per_s"]/max(.002,fitted_response["gain"]),0.,.6)
            if not getattr(self,"high_humidity_feedforward_initialized",False):
                if abs(error)<=tune.far_band:
                    self.integral-=maintenance  # Bumpless activation in an existing hold.
                self.high_humidity_feedforward_initialized=True
            prior=maintenance
        learning = (mode == "hold" and identification_allowed
                    and (self.response_seen or fitted_response is not None and not reference_prior) and not saturated
                    and not output_pending and not gap and not pilot_pending
                    and (gain_direction not in self.response_model.unknown_directions
                         or fitted_response is not None and not reference_prior))
        self.gain_estimate = fitted_response["gain"] if fitted_response is not None and not reference_prior else None
        self.gain_estimates = {direction: model["gain"] for direction, model in self.response_model.fits.items()
                               if not self.response_model._fit_untrusted(model) and not model.get("reference_transfer")}
        reference_gain = .05 if self.kind == "humidity" else .13
        advisory_gain=(fitted_response["gain"] if reference_prior else self.gain_estimate)
        adaptive_scale = (self._clamp(reference_gain / advisory_gain, .15, 1.)
                          if advisory_gain is not None else 1.)
        kp, ki = tune.proportional * adaptive_scale, tune.integral * adaptive_scale
        integral_before = self.integral
        dry_evidence = self.response_model.dry_feedback_evidence
        fresh_dry_response = bool(dry_evidence and
                                 now-dry_evidence.get("response_at",dry_evidence["observed_at"]) <= 120.)
        recent_dry_power = sum(max(0.,min(b,now)-max(a,now-300.))*power
                              for a,b,d,power,g in self.response_model.history if d == -1)
        if observed_unmodeled and not fresh_dry_response and self.dry_load_follow is None:
            # Bound the whole historical-response permission, including P-only
            # correction while thermal variation prevents integral learning.
            self._open_dry_load(now,target,self.response_model.environment_samples[-1][1])
        self._account_dry_load(now)
        context_reacquiring=self._reacquire_dry_context(now,target,pv,active_direction,
            mode!="hold" or gap or output_pending or bool(output_block_reason))
        load_following,load_floor=False,None
        if (mode=="hold" and observed_unmodeled
                and (not fresh_dry_response or self.dry_load_follow is not None)
                and not gap and not output_pending and not output_block_reason
                and not self.response_model.mist_response_pending(now)
                and (local_rate is None or pv+min(0.,local_rate)*90.>target+.25)):
            load_following,load_floor=self._dry_load_following(now,target)
        load_following=bool(load_following and not fresh_dry_response)
        load_state=self.dry_load_follow
        context_fit=self.response_model.usable_fit(-1) if load_state and load_state.get("context_validated_fit_at") else None
        validated_context_fit=bool(context_fit and context_fit.get("fitted_at")==load_state["context_validated_fit_at"])
        load_exhausted=bool(load_state and self._dry_load_exhausted(now,load_state) and not validated_context_fit)
        if load_exhausted:
            load_following=False
        authority_eligible = bool(observed_unmodeled and (fresh_dry_response or load_following)
            and (self.response_model.quiet_environment(now) or load_following
                 or fresh_dry_response and self.response_model.regulating_environment(now)) and recent_dry_power >= 30.
            and not gap and not output_pending and not output_block_reason
            and not self.response_model.mist_response_pending(now)
            and pv-target > .4 and local_rate is not None
            and pv+min(0.,local_rate)*90. > target+.25)
        authority_observed=bool(authority_eligible and fresh_dry_response)
        if gap or not observed_drying:
            self.dry_authority_s = 30.
        elif authority_eligible and active_direction < 0 and reported_output > 0:
            # Increase available ON time only during a warranted correction
            # with current measured drying evidence. This is output authority,
            # not a fitted pump gain or proof of the chamber's physical floor.
            limit=1200.
            if not fresh_dry_response:
                bounded_duty=min(.95,max(0.,-(kp*forecast_error+load_floor)))
                limit=max(30.,15.*bounded_duty/max(.05,1.-bounded_duty))
            self.dry_authority_s=max(self.dry_authority_s,
                min(limit,self.dry_authority_s+2.*max(0.,dt)))
        dry_duty_ceiling = self.dry_authority_s/(self.dry_authority_s+15.)
        feedback_learning = bool(mode == "hold" and observed_unmodeled
            and (fresh_dry_response or load_following)
            and (self.response_model.quiet_environment(now) or load_following
                 or fresh_dry_response and self.response_model.regulating_environment(now)) and not saturated
            and not output_pending and not gap and not output_block_reason
            and not self.response_model.mist_response_pending(now)
            and (local_rate is None or pv+local_rate*60. > target+.25))
        if learning and dt > 0:
            candidate = self._clamp(self.integral + ki * error * dt, -1., 1.)
            projected = prior + kp * forecast_error + candidate
            # Conditional integration avoids winding up against saturation.
            if -1 <= projected <= 1 or (projected > 1 and error < 0) or (projected < -1 and error > 0):
                self.integral = candidate
        elif feedback_learning and dt > 0:
            # Feedback-only load correction: no fitted actuator gain or passive
            # loss is asserted. Its conditional limit follows available measured
            # authority instead of permanently stranding a high-load target.
            candidate = self._clamp(self.integral + (.001 if load_following else .0003)*error*dt,
                                    load_floor if load_following else -1.,0.)
            projected = kp*forecast_error+candidate
            if projected >= -dry_duty_ceiling or error > 0:
                self.integral = candidate
            if load_following and self.integral==integral_before:
                feedback_learning=False
        if observed_unmodeled and error >= 0 and self.integral < 0:
            # A dry maintenance load cannot veto necessary humidification.
            self.integral = min(0.,self.integral + .01*max(dt,0.))
        effort = self._clamp(prior + kp * forecast_error + self.integral, -1., 1.)
        if self.kind=="humidity" and error>=0 and effort<0:
            # Preserve learned I for a later real load; it cannot warrant more
            # drying once the actual measured objective has been reached.
            effort=0.
        if observed_unmodeled and error > 0:
            effort = max(0.,kp*forecast_error)
        if saturated:
            effort = 1. if error > 0 else -1.
        force_stop = False
        reason = "duty"
        if mode == "single":
            # Completion latching remains tied to actual mean PV in interlock.
            effort = 1. if error > .1 else -1. if error < -.1 else 0.
            if active_direction and active_direction * forecast_error <= .05:
                effort = 0.
                reason = "coast_to_target"
        elif (self.kind == "temperature" and effort < 0 and error > -tune.reverse_band
              and self.last_power_direction > 0 and self.last_power_time is not None
              and now - self.last_power_time < 20):
            # Natural decay handles small heating overshoot before active cooling.
            effort = 0.
            reason = "passive_settle"
        desired_sign = 1 if effort > 0 else -1 if effort < 0 else 0
        previous_credit_direction=getattr(self,"credit_direction",None)
        if previous_credit_direction is None:
            old_effort=self.diagnostics.get("demand",0.)
            previous_credit_direction=(1 if old_effort>0 else -1 if old_effort<0 else
                                       active_direction or self.last_power_direction or desired_sign)
        if desired_sign and previous_credit_direction and desired_sign!=previous_credit_direction:
            # Unpaid cooling cannot become a heating dose (or vice versa).
            # Keep earned debit in its own direction across a temporary reversal.
            credits=getattr(self,"direction_credits",{})
            credits[previous_credit_direction]=self.credit
            self.credit=credits.get(desired_sign,0.)
            self.direction_credits=credits
        self.credit_direction=desired_sign or previous_credit_direction
        if desired_sign and self.last_power_direction and desired_sign != self.last_power_direction:
            if self.opposite_demand_direction != desired_sign:
                self.opposite_demand_since = now
                self.opposite_demand_direction = desired_sign
        else:
            self.opposite_demand_since = None
            self.opposite_demand_direction = 0
        if active_direction and desired_sign and desired_sign != active_direction:
            credits=getattr(self,"direction_credits",{})
            credits[active_direction]=self._clamp(credits.get(active_direction,0.)
                -self._clamp(reported_output/100.,0.,1.)*max(0.,dt),-10.,10.)
            self.direction_credits=credits
            requested = 0
            reason = "direction_change"
        else:
            # A permitted Auto channel may still report zero power. Neither PI
            # nor pulse accounting treats that permission as delivered energy.
            delivered = self._clamp(reported_output / 100., 0., 1.) if active_direction else 0.
            observing_blocks = bool(pilot_pending and self.response_model.pilot["phase"] == "observe"
                and not (self.kind == "humidity" and self.response_model.pilot["direction"] < 0
                         and (observed_unmodeled or self.response_model.pilot.get("reacquiring"))))
            credit_dt = 0. if output_pending or observing_blocks else dt
            self.credit = self._clamp(self.credit + (abs(effort) - delivered) * credit_dt,
                                      -10., 10.)
            if (not active_direction and desired_sign
                    and self.diagnostics.get("requested_direction")==desired_sign):
                # A previously requested permission that never became active
                # is not an unlimited backlog of future actuator energy.
                self.credit=min(self.credit,tune.pulse_credit_s)
            if not active_direction:
                requested = desired_sign if (abs(effort) >= .999 or self.credit >= tune.pulse_credit_s) else 0
                if requested == 0 and desired_sign:
                    reason = "pulse_wait"
            else:
                requested = active_direction
                if desired_sign == 0 or (abs(effort) < .999 and self.credit <= -tune.pulse_credit_s):
                    requested = 0
                    reason = "pulse_off"
        if self.kind=="humidity":
            mist_fit=self.response_model.usable_fit(1)
            mist_forecast=self.response_model.forecast(now,pv,1) if mist_fit is not None else None
            indicated_dose=self._mist_indicated_feedback_dose(now,pv,target,active_direction>0,
                warranted=bool(requested>0 or target-pv>.5),allowed=identification_allowed,mode=mode)
            known_dose=(indicated_dose if indicated_dose is not None else
                self._known_mist_dose(now,pv,target,effort,
                    mist_forecast if mist_forecast is not None else predicted,mist_fit,active_direction>0,dt,
                    warranted=requested>0))
            if indicated_dose is not None:requested=1 if indicated_dose>0. else 0
            if known_dose is None:
                known_dose=self._mist_context_bridge_dose(now,pv,target,active_direction>0,
                    warranted=requested>0,mode=mode)
            if known_dose is None:
                known_dose=self._mist_raw_service_dose(now,pv,target,active_direction>0,
                    warranted=bool(requested>0 or target-pv>.5),mode=mode)
                if known_dose is not None and not active_direction:requested=1
            warm=bool(self.response_model.environment_samples and
                      abs(self.response_model.environment_samples[-1][1]-40.)<=1.5)
            if known_dose is not None and (indicated_dose is None or known_dose>0.):
                self.humidity_pulse_s=known_dose
                bridge_plan=bool(self.mist_admission_plan.get('context_bridge') or self.mist_admission_plan.get('raw_service'))
                mist_forecast=(None if bridge_plan or self.mist_admission_plan.get('indicated_feedback') else
                    self.response_model.forecast(now,pv,1,model_override=self.mist_selected_predictor))
                if self.mist_admission_plan.get('raw_service') or self.mist_admission_plan.get('indicated_feedback'):
                    modeled_forecast=None;predicted=pv+max(0.,self.slope)*tune.prediction_s
                if mist_forecast is not None and (active_direction>0 or selected_model_direction>0):
                    modeled_forecast=mist_forecast;predicted=mist_forecast
            elif warm and target>=85.:
                demand=self._clamp(max(0.,effort),0.,.6)
                maintenance=self._clamp(self.minimum_off_s()*demand/max(.1,1.-demand),1.,3.)
                approach=3. if error>8. else 2. if error>3. else 1.
                self.humidity_pulse_s=max(maintenance,approach)
            else:
                self.humidity_pulse_s=1.
            self.mist_unknown_blocked=False
            if known_dose is None:
                if not active_direction and requested>0 and self._mist_service_owns_admission(now,target):
                    # One unresolved RAW response, its freeze sample or an active
                    # far lane owns unqualified admission, not merely its allocator.
                    # Qualified plans already won above; latched doses/OFF/DRY
                    # retain their original path.
                    self.mist_unknown_blocked=True
                    requested,reason=0,'wait_prior_response'
                else:
                    bounded_dose=self._unknown_mist_dose(now,pv,target,mist_fit,mist_forecast)
                    # A far ordinary correction may use the dose already admitted
                    # by the complete conservative envelope. Do not silently
                    # replace it with an unobservable one-second/quarter fragment.
                    self.humidity_pulse_s=(bounded_dose if error>3. else
                        min(self.humidity_pulse_s,bounded_dose))
                    if error<=3. and getattr(self.response_model,"mist_shape_unconfirmed",False):
                        self.humidity_pulse_s=min(self.humidity_pulse_s,self._mist_quantum_s())
            self.mist_requested_execution_mode=(getattr(self,'mist_active_execution_mode',None) if active_direction>0 else
                self.mist_selected_execution_mode if known_dose is not None else self._mist_mode_for_dose(self.humidity_pulse_s))
        # No parallel heater timer based on past average throughput: it ignores
        # delayed energy and can truncate valid PI demand or override an OFF.
        # Clear the retired flag on hot objects; retain their physical clocks.
        self.short_heat_maintenance=False
        dwell = float("inf") if self.last_transition is None else now - self.last_transition
        minimum_dwell = (0. if self.kind=="temperature" and active_direction>0 else
                         self._mist_quantum_s() if self.kind=="humidity" and active_direction>0
                             and getattr(self,"mist_current_fit",False) else
                         self.minimum_on_s(active_direction) if active_direction else
                         self.minimum_off_s(requested or desired_sign))
        local_dry_off_s = max(self.minimum_off_s(requested or desired_sign),15. if local_drying and abs(error) <= 5. else 0.)
        if not active_direction and local_drying:
            minimum_dwell = local_dry_off_s
        if requested != active_direction and dwell < minimum_dwell:
            requested = active_direction
            reason = "minimum_dwell"
        before_response_gate=requested
        requested, dose_reason = self.response_model.gate(requested, active_direction, now,
            pulse_s=self.minimum_on_s(active_direction or requested),
            mist_dose_plan=(dict(at=now,direction=1,target=target,pv=pv,
                generation=self.response_model.generation,
                dose_s=self.minimum_on_s(active_direction or requested),allowed=not self.mist_unknown_blocked)
                if self.kind=="humidity" and known_dose is None else
                dict(at=now,direction=1,target=target,pv=pv,generation=self.response_model.generation,
                    dose_s=self.minimum_on_s(active_direction or requested),allowed=True,raw_feedback_service=True)
                if self.kind=='humidity' and getattr(self,'mist_admission_plan',None)
                    and (self.mist_admission_plan.get('raw_service') or self.mist_admission_plan.get('indicated_feedback')) else None))
        if dose_reason:
            reason = dose_reason
        if context_reacquiring and (before_response_gate<0 or active_direction<0):
            state=self.dry_load_follow
            environment=self.response_model._environment_window(now)
            current_context=bool(self.response_model.regulating_environment(now)
                                 and abs(environment[-1][1]-state["temperature"])<=2.)
            safe_context=(current_context and not gap and output_pending_s<DRY_ACQUISITION_CONFIRM_S
                          and output_block_reason!="device_ceiling"
                          and pv>target+.4 and not load_exhausted
                          and not self.response_model.mist_response_pending(now))
            acquisition=state["context_acquisition"]
            requested,reason=self._unknown_dry_request(now,pv,target,active_direction,reported_output,
                -1,effort,not safe_context or not active_direction and dwell<minimum_dwell,
                acquisition,180.-state.get("powered_s",0.),"dry_context_reacquire",
                "dry_context_observe","dry_context_budget_exhausted")
        requested,cold_retry_reason=self._cold_dry_retry(now,pv,target,active_direction,
            reported_output,requested,effort,gap or output_block_reason=="device_ceiling" or output_pending_s>=DRY_ACQUISITION_CONFIRM_S
            or not active_direction and dwell<minimum_dwell)
        if cold_retry_reason:reason=cold_retry_reason
        # Ultrasonic mist continues reaching the sensors after power stops.
        # Even a learned actuator is dosed in short bursts, with pending dose
        # prediction and the ordinary OFF interval deciding the next burst.
        if active_direction > 0 and self.kind == "humidity":
            start = getattr(self,"mist_power_started_at",None)
            if start is None and reported_output > 0:
                start = self.mist_power_started_at = now
            if start is None:
                requested = 1 if dwell<self._mist_startup_grace_s() else 0
                reason = ("await_mist_output" if requested else "mist_output_unconfirmed") if self.kind=="humidity" else "await_heat_output"
            else:
                duration=(self.heat_maintenance_on_s if self.kind=="temperature" else self.minimum_on_s(1))
                initial=self.mist_active_dose_s
                if getattr(self,'mist_active_execution_mode',None)=='TIMED_LONG':
                    if initial is not None:duration=min(duration,initial)
                    requested=1 if requested>0 and now-start<duration else 0
                elif getattr(self,"mist_current_fit",False) and initial is not None and initial>=1.:
                    # Ordinary feedback/coast may end or continue a known weak
                    # correction each sample; no timer forces cycling at10s.
                    requested=1 if requested>0 and self.mist_continue_allowed else 0
                else:
                    if initial is not None:duration=min(duration,initial)
                    requested = 0 if now-start >= duration else 1
                reason = (("mist_dose_complete" if not requested else "mist_dose") if self.kind=="humidity"
                          else ("heat_maintenance_dose" if not requested else "heat_maintenance"))
        if not active_direction and requested and self.last_power_direction and requested != self.last_power_direction:
            persistent_s = 0. if self.opposite_demand_since is None else now - self.opposite_demand_since
            if requested * error < tune.reverse_band and persistent_s < (25. if self.kind == "humidity" else 15.):
                requested, reason = 0, "direction_settle"
        if local_drying and active_direction < 0 and abs(error) <= 5.:
            available_on = self.dry_authority_s if observed_unmodeled else 30.
            rate_floor = .0005 if observed_unmodeled and available_on>30. else .005
            dry_pulse = self._clamp(.5/max(rate_floor, -(local_rate or 0.)), 5., available_on)
            if observed_unmodeled and recent_dry_power < 30.:
                dry_pulse = min(dry_pulse,5.)
            if dwell >= dry_pulse:
                requested, reason = 0, "local_dry_observe"
        if observed_unmodeled and not active_direction and requested < 0:
            previous_dose_motion = dry_evidence.get("observed_motion_per_power_s",0.)*5.
            if pv-target < previous_dose_motion+.1:
                requested,reason = 0,"dry_minimum_observed_dose"
        if (self.kind=='humidity' and active_direction>0 and indicated_dose==0.
                and self._mist_indicated_active()):
            requested,reason=0,'indicated_feedback_coast'
        next_fit = self.response_model.usable_fit(requested) if requested and not active_direction else None
        service_plan=bool(self.kind=='humidity' and requested>0 and not active_direction
            and self._mist_service_plan_matches(now,pv,target))
        indicated_plan=bool(self.kind=='humidity' and requested>0 and not active_direction
            and self._mist_indicated_plan_matches(now,pv,target))
        if service_plan or indicated_plan:next_fit=None
        if self.kind=="humidity" and requested>0 and not active_direction and getattr(self,"mist_current_fit",False):
            next_fit=(None if service_plan else getattr(self,"mist_selected_predictor",next_fit))
        if service_plan:
            p=self.mist_admission_plan
            if pv+p['cost']>target+p['allowed_upper']:requested,reason=0,'minimum_dose_wait'
        if next_fit is not None:
            minimum_upper=tune.overshoot_limit
            base_forecast = self.response_model.forecast(now, pv, requested,
                model_override=next_fit if self.kind=='humidity' and requested>0 else None)
            minimum_on = self.minimum_on_s(requested)
            if (self.kind=='humidity' and requested>0 and getattr(self,'mist_current_fit',False)
                    and self._mist_admission_matches(now,pv,target,minimum_on)):
                plan=self.mist_admission_plan
                minimum_dose_end=pv+plan['cost']+plan['uncertainty']
                if (plan.get('centered_minimum') is True and plan.get('allowed_upper')==2.5
                        and plan.get('minimum_s')==minimum_on):
                    minimum_upper=2.5
            else:
                minimum_dose_end = (base_forecast + requested * next_fit["gain"] * minimum_on
                                    + next_fit["drift_per_s"] * minimum_on)
            if self.kind=="temperature" and requested>0:
                minimum_dose_end+=next_fit.get("prediction_error_bound",0.)
            if requested * (minimum_dose_end - target) > minimum_upper:
                requested, reason = 0, "minimum_dose_wait"
        if ((active_direction and active_direction * (pv - target) >= tune.overshoot_limit)
                or (requested and requested * (pv - target) >= tune.overshoot_limit)):
            requested, force_stop, reason = 0, True, "overshoot_limit"
        if (modeled_forecast is not None and active_direction
                and dwell >= self.minimum_on_s(active_direction)
                and active_direction * (predicted - target)
                    +(fitted_response.get("prediction_error_bound",0.)
                      if self.kind=="temperature" and active_direction>0 and fitted_response else 0.)
                    >= (.2 if self.kind == "temperature" else .5)):
            requested, reason = 0, "predicted_dose_limit"
        if mode == "single" and abs(error) <= .1:
            requested, force_stop, reason = 0, True, "target_reached"
        if (self.kind == "humidity" and not active_direction and requested > 0
                and not indicated_plan
                and (error > 4. or fitted_response is None)
                and self.slope > 0 and pv + self.slope*60. >= target-.3):
            requested, reason = 0, "mist_coast_to_target"
        if (self.kind=="humidity" and not active_direction and requested>0
                and not indicated_plan
                and (mist_fit is None or mist_fit.get("reference_transfer"))
                and not self.response_model.compensation_ready(now)):
            # An unsupported startup dose cannot teach a lag-compensated model
            # and still consumes the real pending-dose budget. Wait for the
            # existing paired-history readiness, not a new elapsed-time timer.
            requested,reason=0,"mist_environment_observe"
            self.credit=min(self.credit,tune.pulse_credit_s)
            self.response_model.warning="Collecting paired temperature history before unconfirmed mist correction"
        if (self.kind=="humidity" and not active_direction and requested>0
                and (getattr(self,"mist_headroom_blocked",False) or getattr(self,"mist_unknown_blocked",False)
                     or getattr(self,"mist_failed_power_attempts",0)>=8)):
            requested,reason=0,"mist_minimum_dose_wait"
            if getattr(self,"mist_resource_exhausted",False):
                reason="mist_acquisition_budget_exhausted"
                self.response_model.warning="Unconfirmed mist correction reached its finite acquisition allowance"
            elif getattr(self,"mist_unknown_blocked",False):
                self.response_model.warning="Minimum unconfirmed mist dose exceeds current headroom; observing prior response"
        if (self.kind=="humidity" and active_direction>0 and getattr(self,"mist_current_fit",False)
                and predicted>=target+.5):
            requested,reason=0,"mist_coast_to_target"
        if (local_drying and local_rate is not None and local_rate < 0
                and (active_direction < 0 and dwell >= self.minimum_on_s(-1)
                     or not active_direction and requested < 0)
                and pv + local_rate*60. <= target+.25):
            requested, reason = 0, "dry_coast_to_target"
        if (self.kind=="humidity" and pv<=target and (requested<0 or active_direction<0)):
            requested, reason = 0, "dry_target_guard"
        if observed_unmodeled and error > 0 and desired_sign < 0:
            # Negative dry I must not choose the wrong actuator after crossing.
            requested, reason = 0, "dry_target_guard"
        if (self.kind == "humidity" and not active_direction and not requested
                and reason in ("mist_coast_to_target","dry_coast_to_target","minimum_dose_wait","mist_minimum_dose_wait","observe_response")):
            # Waiting for already-delivered mist is not a backlog of unpaid
            # spray commands. Retain at most one future request's credit.
            self.credit=min(self.credit,tune.pulse_credit_s)
            if reason=="mist_minimum_dose_wait" and self.integral>integral_before>=0.:
                self.integral=integral_before
                learning=False
        pilot=self.response_model.pilot
        if (self.kind=="humidity" and active_direction>0
                and (mist_fit is None or mist_fit.get("reference_transfer"))
                and (pilot is not None and pilot["direction"]>0
                     or getattr(self.response_model,"mist_acquisition_epoch",None) is not None)
                and (self.response_model.mist_acquisition_closed_without_predictor()
                     or self.response_model.mist_acquisition_usage()[0]>=MIST_UNKNOWN_ON_BUDGET_S)
                and not self._mist_bridge_active() and not self._mist_service_active() and not self._mist_indicated_active()):
            requested,force_stop,reason=0,True,"mist_acquisition_budget_exhausted"
            self.response_model.warning="Unconfirmed mist correction reached its finite acquisition allowance"
        verification=getattr(self.response_model,"mist_verification",None)
        if (self.kind=="humidity" and active_direction>0 and verification is not None
                and not verification.get("closed") and verification["powered_s"]>=MIST_UNKNOWN_ON_BUDGET_S
                and not self._mist_bridge_active() and not self._mist_service_active() and not self._mist_indicated_active()):
            requested,force_stop,reason=0,True,"mist_verification_budget_exhausted"
        if (self.kind == "humidity" and self.dry_power_since is not None
                and now-self.dry_power_since >= DRY_PUMP_MAX_CONTINUOUS_S):
            if not self.dry_rest_until:
                self.dry_rest_until = now+DRY_PUMP_REST_S
            requested, reason = 0, "dry_pump_rest"
        elif self.kind == "humidity" and self.dry_rest_until > now and requested < 0:
            requested, reason = 0, "dry_pump_rest"
        if (self.kind=="humidity" and load_exhausted and not fresh_dry_response
                and pv>target+.4 and (requested<0 or active_direction<0)):
            requested,reason=0,"dry_progress_unconfirmed"
        if feedback_learning and self.integral < integral_before and reason in (
                "dry_coast_to_target","dry_target_guard","dry_pump_rest",
                "wait_prior_response","observe_response","minimum_dose_wait","overshoot_limit",
                "dry_minimum_observed_dose","dry_progress_unconfirmed") or (feedback_learning and self.integral<integral_before
                and reason=="minimum_dwell" and not load_following):
            self.integral = integral_before
            feedback_learning = False
        if local_drying and not active_direction and reason in (
                "dry_coast_to_target","dry_target_guard","dry_pump_rest","wait_prior_response"):
            self.credit = min(self.credit,tune.pulse_credit_s)
        if self.kind=="humidity" and mode=="hold" and not active_direction and requested<0 and not gap:
            dry_hold=self._dry_start_hold(now,pv,target)
            if dry_hold:
                # Pulse credit keeps accruing so the next run carries the same
                # duty in one piece; the integral must not wind up meanwhile.
                requested,reason=0,dry_hold
                if (self.integral-integral_before)*desired_sign>0 and integral_before*desired_sign>=0:
                    self.integral=integral_before
                learning=feedback_learning=False
        if not active_direction and requested and dwell<minimum_dwell:
            # Final start gate covers every post-allocator override. It never
            # delays an OFF, and uses the retained confirmed-OFF edge clock.
            requested,reason=0,"minimum_off_dwell"
        if (not active_direction and reason in
                ("minimum_dwell","minimum_off_dwell","minimum_dose_wait","observe_response")):
            self.credit=min(self.credit,tune.pulse_credit_s)
            if (self.integral-integral_before)*desired_sign>0 and integral_before*desired_sign>=0:
                self.integral=integral_before
                learning=feedback_learning=False
        preferred_off=minimum_dwell
        if not active_direction and requested and not gap and not indicated_plan:
            preferred_off=max(minimum_dwell,self._preferred_off_s(now,pv,target,requested,dwell))
            if dwell<preferred_off:
                requested,reason=0,"tracking_headroom_wait"
                self.credit=min(self.credit,tune.pulse_credit_s)
                if (self.integral-integral_before)*desired_sign>0 and integral_before*desired_sign>=0:
                    self.integral=integral_before
                    learning=feedback_learning=False
        if gap:
            requested, force_stop, reason = 0, True, "fresh_sample_reacquire"
            self.last_transition = now
        if getattr(self,"credit_direction",None):
            if not hasattr(self,"direction_credits"):self.direction_credits={}
            self.direction_credits[self.credit_direction]=self.credit
        if (self.kind=='humidity' and not active_direction and requested>0
                and self._mist_service_plan_matches(now,pv,target)):
            self._reserve_mist_raw_service(now,pv,target)
            reason='raw_far_lane_service' if self.mist_admission_plan.get('far_lane') else 'raw_feedback_service'
        if (self.kind=='humidity' and not active_direction and requested>0
                and getattr(self,'mist_admission_plan',None)
                and self.mist_admission_plan.get('context_bridge')
                and self._mist_admission_matches(now,pv,target,self.minimum_on_s(1))):
            self._reserve_mist_context_bridge(now,target)
            reason='mist_local_context_bridge'
        if (self.kind=='humidity' and not active_direction and requested>0
                and self._mist_indicated_plan_matches(now,pv,target)):
            self._reserve_mist_indicated(now,pv,target)
            reason='indicated_feedback_tracking'
        gate_reason=("temperature_small_cycle_compensated" if small_cycle_learning else
                     "temperature_ramp_compensated" if ramp_learning else None)
        far_token=self._mist_far_lane_token(True) if self.kind=="humidity" else None
        evidence_token=self._mist_evidence_token(now,bool(far_token)) if self.kind=="humidity" else None
        planner_token=self._mist_planner_token(now,requested,reason) if self.kind=="humidity" else None
        # Logged only for a confident own-route frame or an engaged far lane; otherwise
        # the host's temperature gate text stays in this column.
        logged_planner=planner_token if self.kind=="humidity" and (far_token or getattr(self,'mist_planner_trace',{}).get('rows')) else None
        # gate() may retire a settled identification observer in this step.
        pilot_pending=(self.response_model.pilot is not None
                       and not self.response_model.pilot.get("normal_output_observation"))
        self.diagnostics = dict(
            algorithm=ALGORITHM_VERSION,
            identification=("historical_prior" if reference_prior else "pulse_observed" if fitted_response is not None else "heating_prior"
                            if self.kind == "temperature" and gain_direction > 0 and target >= 35 else "provisional"),
            requested_direction=requested, demand=effort, duty=abs(effort),
            predicted_pv=predicted, rate_per_s=self.slope, integral=self.integral,
            learning=learning, pulse_credit_s=self.credit, reason=reason,
            feedback_integral_learning=feedback_learning,
            drying_feedback_observed=observed_drying,
            dry_available_on_s=self.dry_authority_s,
            dry_available_duty=dry_duty_ceiling,
            dry_authority_observed=authority_observed,
            dry_load_following=load_following,
            dry_load_integral_floor=load_floor,
            dry_load_progress_refills=(self.dry_load_follow["refills"] if self.dry_load_follow else 0),
            dry_load_on_remaining_s=(max(0.,180.-load_state.get("powered_s",0.)) if load_state else 180.),
            dry_load_budget_exhausted=load_exhausted,
            dry_load_total_powered_s=(load_state.get("total_powered_s",0.) if load_state else 0.),
            dry_context_reacquiring=context_reacquiring,
            dry_context_reacquired_at=(load_state.get("context_reacquired_at") if load_state else None),
            dry_context_attempts=(load_state.get("context_acquisition",{}).get("attempts_without_progress") if load_state else None),
            dry_context_original_deadline=(load_state.get("legacy_original_deadline",load_state.get("context_wall_deadline")) if load_state else None),
            dry_context_recovery_deadline=(load_state.get("legacy_recovery_deadline") if load_state else None),
            dry_unknown_retry_powered_s=(self.dry_unknown_retry["powered_s"] if self.dry_unknown_retry else None),
            dry_unknown_retry_started_at=(self.dry_unknown_retry["started_at"] if self.dry_unknown_retry else None),
            force_stop=force_stop, min_dwell_s=minimum_dwell, preferred_off_s=preferred_off,
            min_on_s=self.minimum_on_s(active_direction or requested or sector), min_off_s=local_dry_off_s,
            prediction_s=tune.prediction_s, overshoot_limit=tune.overshoot_limit,
            filtered_pv=pv, decision=reason,
            on_dwell_s=dwell if active_direction and math.isfinite(dwell) else 0.,
            off_dwell_s=dwell if not active_direction and math.isfinite(dwell) else 0.,
            gain_prior=.13 if self.kind == "temperature" and gain_direction > 0 and target >= 35 else None,
            gain_estimate=self.gain_estimate,
            gain_estimate_direction=gain_direction,
            response_status=("local_rate" if local_drying else
                             "historical_prior" if reference_prior else
                             "unconfirmed" if pilot_pending and self.response_model.pilot.get("unsupported")
                             else "observing" if pilot_pending and self.response_model.pilot["phase"] == "observe"
                             else "probing" if pilot_pending else "pending" if output_pending
                             else "observed" if fitted_response or self.response_seen else "provisional"),
            response_samples=self.response_samples,
            dry_pump_continuous_s=(now-self.dry_power_since if self.dry_power_since is not None else 0.),
            dry_pump_rest_remaining_s=max(0., self.dry_rest_until-now),
            adaptive_scale=adaptive_scale,
            coast_remaining_s=(max(0., 45 - (now - self.response_model.pilot["off_time"]))
                               if self.response_model.pilot is not None
                                  and not self.response_model.pilot.get("normal_output_observation")
                                  and self.response_model.pilot["phase"] == "observe" else 0.),
            output_pending_s=output_pending_s,
            output_block_reason=output_block_reason if output_pending else None,
            warning=("No verified drying progress; finite acquisition paused" if reason in ("unknown_dry_budget_exhausted","dry_context_budget_exhausted")
                     else "No verified drying progress; bounded correction paused" if load_exhausted and not fresh_dry_response and pv>target+.4
                     else "Device setpoint/hysteresis is limiting output" if output_pending_s >= 5 and output_block_reason == "device_ceiling"
                     else "Enabled output is not responding" if output_pending_s >= 5 else self.response_model.warning),
            response_model=dict(fitted_response) if fitted_response is not None else None,
            effective_identification_allowed=identification_allowed,
            # The host logs this nullable text; the far token has no control effect.
            learning_gate_reason='|'.join(x for x in (gate_reason,far_token,logged_planner,evidence_token) if x) or None,
            response_gain=fitted_response.get("gain") if fitted_response is not None else None,
            response_delay_s=fitted_response.get("delay_s") if fitted_response is not None else None,
            response_tau_s=fitted_response.get("tau_s") if fitted_response is not None else None,
            prediction_error_bound=(fitted_response.get("prediction_error_bound",0.) if fitted_response else 0.),
            passive_drift_per_s=fitted_response.get("drift_per_s") if fitted_response is not None else None,
            pending_response=self.response_model.pending_effect(now,sector),
        )
        if self.kind=="humidity":
            self.diagnostics.update(mist_dose_s=self.minimum_on_s(1),
                indicated_feedback=(dict((k,v) for k,v in getattr(self.response_model,'mist_indicated_feedback',{}).items()
                    if k in ('engaged','rung','permissions','actual_s','rolling_exposure','wetting_limit_s','status'))),
                mist_far_lane=self._mist_far_lane_token(),
                mist_fit_evidence=self._mist_evidence_token(now),
                mist_planner_trace=planner_token,
                mist_host_quantum_s=self._mist_quantum_s(),
                mist_known_fit=getattr(self,"mist_current_fit",False),
                mist_waveform_proof=self.response_model.qualified_mist_request_s(mist_fit) is not None,
                mist_prediction_confident=self.response_model.mist_prediction_confident(mist_fit),
                mist_validation_status=mist_fit.get("mist_validation_status") if mist_fit else None,
                mist_input_authority_s=self.response_model.mist_input_authority(mist_fit),
                mist_latency_margin_s=self._mist_latency_margin(),
                mist_typed_timing_count=sum(tuple(row.get("context",()))==(self._mist_quantum_s(),self._mist_startup_grace_s())
                    for row in getattr(self,"mist_typed_off_samples",[])))
            indicated=getattr(self.response_model,'mist_indicated_feedback',{})
            if (indicated.get('engaged') and not output_pending and self.diagnostics.get('warning') in (
                    'Minimum unconfirmed mist dose exceeds current headroom; observing prior response',
                    'Unconfirmed mist correction reached its finite acquisition allowance',MIST_ALTERNATIVE_UNCONFIRMED)):
                self.diagnostics['mist_observation']=self.diagnostics['warning']
                self.diagnostics['warning']=''
            authority=self._mist_selected_authority(now,mist_fit,force_stop)
            self.diagnostics["mist_selected_authority"]=authority
            if authority and self.diagnostics.get("warning")==MIST_ALTERNATIVE_UNCONFIRMED:
                # Only this benign text is about an unaccepted alternative. The
                # stored warning, proof state and telemetry are all left intact.
                try:
                    self.diagnostics["mist_observation"]=self._mist_observation_warning(now,pv,target,"")
                except Exception:
                    pass
                self.diagnostics["warning"]=""
            if self.diagnostics.get("warning"):
                try:
                    self.diagnostics["warning"]=self._mist_observation_warning(now,pv,target,self.diagnostics["warning"])
                except Exception:
                    pass  # Diagnostic failure never changes control or its original warning.
        return dict(self.diagnostics)
