"""Measured-air pre-drying for downward Software/Hold target changes.

This is a target planner, not an actuator controller or a wall-temperature proof.
Two C is an engineering dew-point margin. Stages limit the requested vapor
reduction to roughly one half before cooling; no fixed temperature/RH table.
Every physical action still goes through the existing verified target Apply.
"""
import math
import uuid


def finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def saturation_log(temperature):
    # Same ASHRAE liquid-water equation as the unchanged response model.
    if not finite(temperature) or not 0. <= temperature <= 200.:
        raise ValueError('Transition air temperature outside 0..200 C')
    k = temperature + 273.15
    return (-5800.2206/k + 1.3914993 - .048640239*k + .000041764768*k*k
            - .000000014452093*k*k*k + 6.5459673*math.log(k))


def air_state(channels, observed_at, now):
    if not finite(observed_at) or not finite(now) or not 0. <= now-observed_at <= 3.:
        raise ValueError('Fresh paired air readings required for target transition')
    if len(channels) != 4 or any(not isinstance(c, dict) or c.get('sensor_error')
            or not finite(c.get('pv')) for c in channels):
        raise ValueError('Four valid air sensors required for target transition')
    temperatures = [c['pv'] for c in channels[:2]]
    humidities = [c['pv'] for c in channels[2:]]
    if any(not 0. <= t <= 200. for t in temperatures) or any(not 0. <= h <= 100. for h in humidities):
        raise ValueError('Air readings outside transition calculation domain')
    t, h = max(temperatures), max(humidities)
    log_vapor = saturation_log(t) + math.log(max(h, 1e-12)/100.)
    # Below-freezing dew points are conservatively reported as zero. This
    # planner therefore refuses automatic protected targets <=2 C.
    lo, hi = 0., t
    for _ in range(48):
        mid = (lo+hi)/2.
        if saturation_log(mid) < log_vapor: lo = mid
        else: hi = mid
    return dict(temperature=t, low_temperature=min(temperatures), humidity=h,
                low_humidity=min(humidities), dew_point=hi, at=observed_at)


def floor_step(value, step):
    return round(math.floor((value+1e-10)/step)*step, max(0,round(-math.log10(step))))


class TargetTransition:
    margin = 2.
    rebound_margin = 1.  # one C hysteresis, not a sensor-accuracy assertion

    def __init__(self):
        self.id = None
        self.active = False
        self.phase = 'complete'
        self.hint_visible = False
        self.requires_pre_dry = False
        self.dry_only = False  # retained until replacement effective targets verify
        self.requested = [None]*4
        self.effective = [None]*4
        self.stage_index = 0
        self.stage_temperature = None
        self.dew_point = None
        self.release_threshold = None
        self.samples = []
        self.last_at = float('-inf')
        self.run_id = self.session_id = None
        self.stop_revision = self.revision = None

    def cancel(self):
        self.active = False
        self.phase = 'cancelled'
        self.hint_visible = False
        self.samples = []

    def dismiss(self, identifier):
        if not self.active or type(identifier) is not str or identifier != self.id: return False
        self.hint_visible = False
        return True

    def snapshot(self):
        return dict(id=self.id, active=self.active, phase=self.phase,
                    requested_targets=dict(temperature=self.requested[0], humidity=self.requested[2]),
                    effective_targets=dict(temperature=self.effective[0], humidity=self.effective[2]),
                    dew_point=self.dew_point, release_threshold=self.release_threshold,
                    hint_visible=self.hint_visible, requires_pre_dry=self.requires_pre_dry, stage_index=self.stage_index,
                    stage_temperature=self.stage_temperature)

    def begin(self, requested, previous, air, *, run_id, session_id, stop_revision,
              revision, temperature_step=.1, humidity_step=.1):
        self.requested = list(requested)
        self.effective = list(requested)
        if (requested[0] is None or requested[2] is None or previous[0] is None
                or requested[0] >= previous[0]): return False
        if requested[0] <= self.margin:
            raise ValueError('Automatic dew-point protection requires a temperature target above 2 C')
        self.id = uuid.uuid4().hex
        self.active = True
        self.run_id, self.session_id = run_id, session_id
        self.stop_revision, self.revision = stop_revision, revision
        self.temperature_step, self.humidity_step = temperature_step, humidity_step
        self.hold_ceiling = previous[0]
        self.dew_point = air['dew_point']
        self.hint_visible = air['dew_point'] > requested[0]-self.margin
        self.requires_pre_dry = self.hint_visible
        self._stage(air)
        return True

    def matches(self, run_id, session_id, stop_revision, revision):
        return self.active and (self.run_id, self.session_id, self.stop_revision, self.revision) == (
            run_id, session_id, stop_revision, revision)

    def accepted(self, revision):
        self.revision = revision

    def _stage(self, air):
        final = self.requested[0]
        current = air['temperature']
        self.dew_point = air['dew_point']
        final_safe = air['dew_point'] <= final-self.margin
        # Direct cooling if already dry: no pre-dry hint, but humidity stays
        # disabled until final T is reached, so it cannot undo the dry state.
        if final_safe:
            stage = final
        else:
            final_rh = 100.*math.exp(saturation_log(final-self.margin)-saturation_log(current))
            if final_rh >= air['humidity']/2.:
                stage = final
            else:
                # Invert current half-vapor pressure using the same bounded math.
                log_vapor = saturation_log(current)+math.log(max(air['humidity']/2., 1e-12)/100.)
                lo, hi = 0., current
                for _ in range(48):
                    mid = (lo+hi)/2.
                    if saturation_log(mid) < log_vapor: lo = mid
                    else: hi = mid
                stage = max(final, (current+final)/2., hi+self.margin)
                stage = min(stage, current-self.temperature_step)
                stage = max(final, floor_step(stage, self.temperature_step))
        self.stage_index += 1
        self.stage_temperature = stage
        self.release_threshold = stage-self.margin
        self.samples = []
        if air['dew_point'] <= self.release_threshold:
            self.phase = 'cooling'
            self.effective = [stage, stage, None, None]
        else:
            self._predry(air)

    def _predry(self, air):
        self.phase = 'pre_dry'
        self.dry_only = True
        hold = floor_step(min(self.hold_ceiling, air['low_temperature']), self.temperature_step)
        safe_rh = 100.*math.exp(saturation_log(self.release_threshold)-saturation_log(air['temperature']))
        # Pair-mean controller target accounts for the observed pair difference.
        # Independent dry-only direction guard remains mandatory even if the
        # difference later changes; this target alone is not that guard.
        # The existing humidity far band is 5 RH; one additional engineering
        # point keeps ordinary DRY in its far correction until the measured DP
        # endpoint, where the host disables H. Not a forced continuous lease.
        target = max(0., floor_step(min(safe_rh-(air['humidity']-air['low_humidity'])/2.-6.,
                                       air['low_humidity']), self.humidity_step))
        self.effective = [hold, hold, target, target]
        self.samples = []

    def observe(self, air):
        if not self.active or air['at'] <= self.last_at: return None
        self.last_at = air['at']
        self.dew_point = air['dew_point']
        if self.phase == 'pre_dry':
            if air['dew_point'] <= self.release_threshold:
                self.phase = 'cooling'
                self.samples = []
                self.effective = [self.stage_temperature]*2+[None, None]
                return list(self.effective)
            return None
        # Do not resume the final humidity group at an intermediate stage.
        if air['dew_point'] > self.stage_temperature-self.rebound_margin:
            self._predry(air)
            return list(self.effective)
        self.samples.append((air['at'], air['low_temperature'], air['temperature']))
        self.samples = [x for x in self.samples if air['at']-x[0] <= 40.]
        points = [x for x in self.samples if air['at']-x[0] <= 30.]
        stable = (len(points) >= 2 and points[-1][0]-points[0][0] >= 27.
                  and max(b[0]-a[0] for a,b in zip(points, points[1:])) <= 3.
                  and max(x[2] for x in points)-min(x[1] for x in points) <= 1.
                  and all(abs(t-self.stage_temperature) <= .5 for t in (air['temperature'],air['low_temperature'])))
        if not stable or air['dew_point'] > self.release_threshold: return None
        if self.stage_temperature == self.requested[0]:
            self.phase, self.active, self.hint_visible = 'complete', False, False
            self.effective = list(self.requested)
        else:
            self._stage(air)
        return list(self.effective)
