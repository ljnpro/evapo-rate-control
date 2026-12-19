"""Software pair interlock; caller owns serialization and emergency shutdown.

Only controller.set_output_disabled is written here. prepare() disables all
outputs; the caller then writes selected groups' SP and calls arm(). A pair of
None targets leaves that group disabled. Device PID is untouched.
Disable flags are protocol acknowledgements, not physical contact feedback.
No serial connection, worker, sleep or filesystem operation is created here.
"""
from __future__ import annotations

from dataclasses import dataclass
from collections import deque
import copy
import math
import time
from typing import Callable
from control import SoftwarePairController
from protocol import SafeEnableDeferred


class InterlockFault(RuntimeError):
    """Latched interlock failure; caller must attempt all-channel shutdown."""


class InterlockInterrupted(InterlockFault):
    """An emergency request interrupted an in-flight control operation."""


@dataclass
class _Pair:
    name: str
    high_channel: int
    low_channel: int
    high_phase: str
    low_phase: str
    start_band: float
    stop_band: float
    max_difference: float
    target: float | None = None
    phase: str = "disabled"
    active_channel: int | None = None
    may_be_active: bool = False
    blocked_until: float = 0.0
    mean_pv: float | None = None
    sensor_difference: float | None = None
    difference_warning: bool = False
    reached: bool = False
    control: SoftwarePairController | None = None
    control_direction: int = 0
    single_direction: int = 0
    feedback_channel: int | None = None
    feedback_selection_reason: str = ""
    enable_deferred_until: float = 0.0
    enable_warning: str = ""


class InterlockSupervisor:
    """Four-channel mutual exclusion with a minimum off interval per pair.

    The caller must hold its write gate for prepare/arm/tick and must latch an
    emergency independently before waiting for that gate. should_stop is checked
    immediately before and after every controller call. Exceptions latch this
    supervisor; they never silently retry or enable another channel.

    ``now`` is a monotonic timestamp at method entry. Actual controller-call
    duration is added when starting an off timer, so slow serial I/O cannot
    shorten the configured minimum. Tests can inject a deterministic clock.
    """

    def __init__(self, should_stop: Callable[[], bool] | None = None,
                 deadtime_s: float = 5.0,
                 clock: Callable[[], float] = time.monotonic):
        if isinstance(deadtime_s, bool) or not isinstance(deadtime_s, (int, float)) or not math.isfinite(deadtime_s) or deadtime_s < 1:
            raise ValueError("The pair off interval must be at least 1 second.")
        self.should_stop = should_stop or (lambda: False)
        self.deadtime_s = float(deadtime_s)
        self.clock = clock
        self._device_states = {}
        self.mist_hooks = None
        self._device_off_since = {}
        # Compressor time is separate from the ordinary five-second pair
        # interval. It survives resets, source changes and USB-port rebinding.
        # Unknown startup history must never grant an immediate compressor start.
        self.compressor_min_off_s = 300.0
        self.compressor_blocked_until = self.clock() + self.compressor_min_off_s
        self._compressor_may_be_active = False
        self._compressor_devices = set()
        self._device_key = ("default",)
        self.pairs = self._new_pairs()
        self._device_states[self._device_key] = self.pairs
        self._off_since = self._device_off_since.setdefault(self._device_key, dict.fromkeys(range(1, 5)))
        self.reset()

    @staticmethod
    def _new_pairs():
        return [
            _Pair("temperature", 1, 2, "cooling", "heating", .3, .1, 1.5),
            _Pair("humidity", 3, 4, "drying", "humidifying", 2., .5, 8.),
        ]

    def reset(self):
        """Disarm without forgetting possible output activity or off deadlines.

        An emergency may interrupt enable before its readback. Keep that attempt
        until quiesce confirms off; neither reset nor Start grants a fresh timer.
        """
        for pair in self.pairs:
            pair.target = None
            pair.reached = False
            if pair.active_channel is None:
                pair.phase = "disabled"
        self.prepared = False
        self.armed = False
        self.fault = None
        self._last_now = None
        self.control_mode = "single"
        self.operation = "experiment"
        self._compressor_reported_running = False
        self.cooling_end_reason = None
        self.control_engine = "legacy"
        self.operating_setpoints = (None, None, None, None)
        # RH identification follows the physical temperature pair, never a
        # feedback controller's resettable/quantized one-tick derivative.
        self._temperature_history = deque()
        self._humidity_identification_history = deque()
        self._temperature_identify_after = float("-inf")
        self._temperature_gate = dict(allowed=False, reason="temperature_history",
                                      trend_per_s=None, span_s=0.)
        for pair in self.pairs:
            if pair.control is not None:
                pair.control.reset()
        self._suspended_pairs = set()

    def bind_device(self, key):
        """Select a caller-supplied identity, retaining history when switching back.

        Use (mode, normalized_port, address); changing baud does not identify a
        different physical device. The caller must stop before switching ports.
        """
        try:
            hash(key)
        except TypeError as exc:
            raise ValueError("Device identity must be hashable.") from exc
        self._device_key = key
        if key not in self._compressor_devices:
            self._compressor_devices.add(key)
            self.compressor_blocked_until = max(self.compressor_blocked_until,
                                                self.clock() + self.compressor_min_off_s)
        self.pairs = self._device_states.setdefault(key, self._new_pairs())
        self._off_since = self._device_off_since.setdefault(key, dict.fromkeys(range(1, 5)))
        self.reset()

    @staticmethod
    def minimum_output_off_s(channel):
        # Independent actuator wear floors; ON duration remains adaptive.
        if channel not in (1, 2, 3, 4):
            raise ValueError("Channel must be 1–4.")
        return 300. if channel == 1 else 10. if channel == 3 else 5.

    def output_off_remaining(self, channel, now=None):
        stamp = self._timestamp(now)
        since = self._off_since[channel]
        return (self.minimum_output_off_s(channel) if since is None else
                max(0., self.minimum_output_off_s(channel) - (stamp - since)))

    def confirmed_output_off_ages(self, now=None):
        stamp = self._timestamp(now)
        return {channel: None if since is None else max(0., stamp - since)
                for channel, since in self._off_since.items()}

    def restore_output_off_ages(self, ages, now=None):
        """Restore device-bound verified OFF elapsed times; absence proves nothing."""
        if (not isinstance(ages, dict) or set(ages) - {1, 2, 3, 4}
                or any(isinstance(age, bool) or not isinstance(age, (int, float))
                       or not math.isfinite(age) or age < 0 for age in ages.values())):
            raise ValueError("Verified OFF ages require channel IDs and finite nonnegative seconds.")
        stamp = self._timestamp(now)
        for channel, age in ages.items():
            # Called only when binding/restoring this device, before its fresh
            # snapshot. A fresh ON readback invalidates the imported proof.
            restored = stamp - age
            previous = self._off_since[channel]
            self._off_since[channel] = restored if previous is None else max(previous, restored)

    def invalidate_output_off_proof(self):
        """A newly opened/replugged serial device has uncertain continuity."""
        self._off_since.update(dict.fromkeys(range(1, 5)))

    def _observe_output_off(self, channels, stamp):
        for channel in channels:
            identity = channel["id"]
            if not channel["output_disabled"]:
                self._off_since[identity] = None
            elif self._off_since[identity] is None:
                self._off_since[identity] = stamp

    def _timestamp(self, now):
        stamp = self.clock() if now is None else now
        if isinstance(stamp, bool) or not isinstance(stamp, (float, int)) or not math.isfinite(stamp):
            raise ValueError("A finite monotonic timestamp is required.")
        return float(stamp)

    def _temperature_regime_changed(self, stamp):
        self._temperature_history.clear()
        self._humidity_identification_history.clear()
        self._temperature_identify_after = stamp + 60.
        self._temperature_gate = dict(allowed=False, reason="temperature_regime_settle",
                                      trend_per_s=None, span_s=0.)

    def _observe_temperature_trend(self, stamp):
        """Separate small steady cycles from sustained thermal movement.

        The short trend retains prompt detection. A bounded four-minute Hold
        cycle may also permit provisional RH learning, but never a long-window
        drift. These are raw pair means, independent of Classic sensor changes.
        """
        value = self.pairs[0].mean_pv
        history = self._temperature_history
        if value is None:
            history.clear()
            self._humidity_identification_history.clear()
            self._temperature_gate = dict(allowed=False, reason="temperature_unavailable",
                                          trend_per_s=None, span_s=0.)
            return
        if history and (stamp < history[-1][0] or stamp - history[-1][0] > 10.):
            history.clear()
            self._humidity_identification_history.clear()
        if not history or stamp > history[-1][0]:
            history.append((stamp, value))
        else:
            history[-1] = (stamp, value)
        while history and stamp - history[0][0] > 240.:
            history.popleft()
        humidity = self.pairs[1].mean_pv
        joint = self._humidity_identification_history
        if humidity is None:
            joint.clear()
        else:
            if joint and joint[-1][0] == stamp:
                joint[-1] = (stamp, value, humidity)
            else:
                joint.append((stamp, value, humidity))
            while joint and stamp - joint[0][0] > 90.:
                joint.popleft()
        short = [(t, v) for t, v in history if stamp - t <= 30.]
        span = stamp - short[0][0]

        def fitted_trend(points):
            # Shift timestamps before summing to retain precision for long
            # monotonic uptimes. Do not replace missing trends with zero.
            origin = points[0][0]
            times = [t - origin for t, _ in points]
            avg_time = sum(times) / len(times)
            avg_value = sum(v for _, v in points) / len(points)
            denominator = sum((t - avg_time) ** 2 for t in times)
            if denominator > 0:
                return sum((t - avg_time) * (v - avg_value)
                           for t, (_, v) in zip(times, points)) / denominator
            return None

        trend = fitted_trend(short) if len(short) >= 10 and span >= 20. else None
        long_trend, band, turns = None, None, 0
        steady_cycle = False
        target = self.pairs[0].target
        if len(history) >= 60 and stamp - history[0][0] >= 230.:
            long_trend = fitted_trend(history)
            values = sorted(v for _, v in history)
            band = values[round(.95 * (len(values) - 1))] - values[round(.05 * (len(values) - 1))]
            bins = {}
            for t, v in history:
                bins.setdefault(int(t / 5.), []).append(v)
            smoothed = [sum(group) / len(group) for group in bins.values()]
            direction, extreme = 0, smoothed[0]
            for v in smoothed[1:]:
                if direction >= 0:
                    if v > extreme:
                        extreme = v
                    elif extreme - v >= .15:
                        turns += 1
                        direction, extreme = -1, v
                elif v < extreme:
                    extreme = v
                elif v - extreme >= .15:
                    turns += 1
                    direction, extreme = 1, v
            # Repeated real reversals distinguish a regulating cycle from a
            # slow ramp with quantization noise. No T->RH gain is inferred.
            steady_cycle = (self.control_mode == "hold" and target is not None
                            and long_trend is not None and abs(long_trend) <= .08 / 60.
                            and band <= .9 and values[-1] - values[0] <= 1.25
                            and turns >= 4 and abs(sum(values) / len(values) - target) <= .6)
        approaching = target is not None and abs(value - target) > 1.
        drifting = long_trend is not None and abs(long_trend) > .08 / 60.
        thermal_correlation = None
        thermal_correlation_lag = None
        if len(joint) >= 30 and stamp - joint[0][0] >= 50.:
            joint_points = list(joint)
            for lag in (0., 5., 10., 20.):
                aligned, earlier = [], 0
                for t, _, humidity_value in joint_points:
                    while earlier + 1 < len(joint_points) and joint_points[earlier + 1][0] <= t - lag:
                        earlier += 1
                    if 0 <= t - lag - joint_points[earlier][0] <= 2.:
                        aligned.append((t, joint_points[earlier][1], humidity_value))
                if len(aligned) < 20 or aligned[-1][0] - aligned[0][0] < 45.:
                    continue
                x = [t - aligned[0][0] for t, _, _ in aligned]
                x_mean = sum(x) / len(x)
                x_var = sum((t - x_mean) ** 2 for t in x)
                residuals = []
                for index in (1, 2):
                    values = [row[index] for row in aligned]
                    mean = sum(values) / len(values)
                    slope = sum((t - x_mean) * (v - mean) for t, v in zip(x, values)) / x_var
                    residuals.append([v - mean - slope * (t - x_mean) for t, v in zip(x, values)])
                t_power = sum(v * v for v in residuals[0])
                h_power = sum(v * v for v in residuals[1])
                if t_power / len(aligned) >= .04 ** 2 and h_power / len(aligned) >= .03 ** 2:
                    correlation = sum(a * b for a, b in zip(*residuals)) / math.sqrt(t_power * h_power)
                    if thermal_correlation is None or abs(correlation) > abs(thermal_correlation):
                        thermal_correlation, thermal_correlation_lag = correlation, lag
        humidity_control = self.pairs[1].control
        response_model = humidity_control.response_model if humidity_control is not None else None
        identifying_response = (response_model is None or response_model.pilot is not None
                                or not response_model.fits)
        # Correlation only vetoes a new causal response claim. Once a response
        # has been observed, incidental T/RH cycle alignment must not freeze
        # the running PI integrator indefinitely.
        quiet_cycle = (trend is not None and len(history) >= 60
                       and stamp-history[0][0] >= 60.
                       and max(v for _,v in history)-min(v for _,v in history) <= 1.)
        thermally_confounded = (identifying_response and not quiet_cycle
                                and thermal_correlation is not None and abs(thermal_correlation) >= .65)
        reason = ("temperature_regime_settle" if stamp < self._temperature_identify_after else
                  "temperature_history" if trend is None else
                  "temperature_approach" if approaching else
                  "temperature_drifting" if drifting else
                  "temperature_humidity_coupling" if thermally_confounded else
                  "temperature_regulating" if steady_cycle or quiet_cycle else
                  "temperature_moving" if abs(trend) > .5 / 60. else "temperature_steady")
        self._temperature_gate = dict(allowed=reason in ("temperature_steady", "temperature_regulating"),
                                      reason=reason, trend_per_s=trend, span_s=span,
                                      long_trend_per_s=long_trend, regulation_band=band,
                                      regulation_reversals=turns, thermal_correlation=thermal_correlation,
                                      thermal_correlation_lag_s=thermal_correlation_lag)

    def _identification_allowed(self, pair):
        return pair.name == "temperature" or self._temperature_gate["allowed"]

    def cooldowns(self, now=None):
        """Return per-pair seconds remaining even while the pair is unselected."""
        stamp = self._timestamp(now)
        return {pair.name: max(0., pair.blocked_until - stamp) for pair in self.pairs}

    def compressor_state(self, now=None):
        stamp = self._timestamp(now)
        remaining = max(0., self.compressor_blocked_until - stamp, self.output_off_remaining(1, stamp))
        return dict(remaining_s=remaining, min_off_s=self.compressor_min_off_s,
                    active=self._compressor_may_be_active,
                    available=not self._compressor_may_be_active and remaining <= 0.)

    def restore_compressor_cooldown(self, seconds, now=None):
        if (isinstance(seconds, bool) or not isinstance(seconds, (int, float))
                or not math.isfinite(seconds) or seconds < 0):
            raise ValueError("Compressor cooldown must be finite nonnegative seconds.")
        self.compressor_blocked_until = max(self.compressor_blocked_until,
                                            self._timestamp(now) + min(seconds, self.compressor_min_off_s))

    def restore_cooldowns(self, mapping, now=None):
        """Import already elapsed-adjusted saved intervals, extending only.

        The caller owns device identity, durable UTC timestamps and file I/O.
        Older saved intervals are clamped to the currently configured interval.
        """
        if not isinstance(mapping, dict) or set(mapping) - {"temperature", "humidity"}:
            raise ValueError("Cooldowns must contain temperature and/or humidity seconds.")
        if any(isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0 for value in mapping.values()):
            raise ValueError("Restored cooldowns must be finite nonnegative seconds.")
        stamp = self._timestamp(now)
        for pair in self.pairs:
            pair.blocked_until = max(pair.blocked_until, stamp + min(self.deadtime_s, mapping.get(pair.name, 0.)))
            if pair.target is not None and pair.active_channel is None:
                pair.phase = self._off_phase(pair, stamp)

    @staticmethod
    def _off_phase(pair, stamp):
        return ("disabled" if pair.target is None else "reached" if pair.reached else
                "buffer" if stamp < pair.blocked_until else "idle")

    def _record_off(self, pair, stamp):
        if pair.name == "temperature" and self._compressor_may_be_active:
            self.compressor_blocked_until = max(self.compressor_blocked_until,
                                                stamp + self.compressor_min_off_s)
            self._compressor_may_be_active = False
        was_active = pair.may_be_active or pair.active_channel is not None
        if was_active:
            pair.blocked_until = max(pair.blocked_until, stamp + self.deadtime_s)
            if pair.control is not None:
                pair.control.transition(0, stamp, reported_output=0.)
        pair.may_be_active = False
        pair.active_channel = None
        pair.phase = self._off_phase(pair, stamp)

    def quiesce(self, channels, now=None):
        """Accept confirmed four-channel off readback after emergency shutdown.

        No controller call or stop-callback check is made. Only a prior possible
        enable starts a new interval; repeated off acknowledgements preserve the
        original deadline. Failed confirmation retains all activity history.
        """
        channels = self._validate_snapshot(channels)
        self._all_disabled(channels)
        stamp = self._timestamp(now)
        self._observe_output_off(channels, stamp)
        for pair in self.pairs:
            self._record_off(pair, stamp)
        self.prepared = self.armed = False
        self._last_now = None
        return self.cooldowns(stamp)

    def observe_outputs(self, channels):
        """Remember output activity and both-sensor mean/difference telemetry."""
        channels = self._validate_snapshot(channels)
        self._observe_output_off(channels, self.clock())
        if not channels[0]["output_disabled"]:
            self._compressor_may_be_active = True
        for pair in self.pairs:
            observations = [channels[i-1] for i in (pair.high_channel, pair.low_channel)]
            if any(not channel["output_disabled"] for channel in observations):
                pair.may_be_active = True
            if all(self._valid_reading(channel) for channel in observations):
                a, b = (channel["pv"] for channel in observations)
                pair.mean_pv = a / 2 + b / 2
                difference = abs(a - b)
                # Actual protocol PV values are bounded. Keep JSON serializable
                # even for synthetic finite values whose difference overflows.
                pair.sensor_difference = difference if math.isfinite(difference) else None
                pair.difference_warning = difference > pair.max_difference
            else:
                pair.mean_pv = pair.sensor_difference = None
                pair.difference_warning = False
        return channels

    @staticmethod
    def _valid_reading(channel):
        pv = channel.get("pv")
        return (not channel.get("sensor_error") and not isinstance(pv, bool)
                and isinstance(pv, (int, float)) and math.isfinite(pv))

    @staticmethod
    def _targets(targets, allow_empty=False):
        if isinstance(targets, dict):
            targets = [targets.get("temperature")] * 2 + [targets.get("humidity")] * 2
        if not isinstance(targets, (list, tuple)) or len(targets) != 4:
            raise ValueError("Four targets or temperature/humidity targets are required.")
        if any(x is not None and (isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x)) for x in targets):
            raise ValueError("Targets must be finite numbers.")
        if targets[0] != targets[1] or targets[2] != targets[3]:
            raise ValueError("Each sensor pair must share exactly the same setpoint.")
        if not allow_empty and targets[0] is None and targets[2] is None:
            raise ValueError("Select at least one control group.")
        if targets[2] is not None and not 0 <= targets[2] <= 100:
            raise ValueError("The humidity target must be between 0 and 100 percent RH.")
        return tuple(None if value is None else float(value) for value in (targets[0], targets[2]))

    @staticmethod
    def _operating_targets(target_values, engine, operating_setpoints):
        if engine not in ("legacy", "classic", "software"):
            raise ValueError("Control engine must be classic or software (or internal legacy).")
        logical = tuple(value for target in target_values for value in (target, target))
        if operating_setpoints is None:
            if engine != "legacy":
                raise ValueError("Optimized control requires explicit operating setpoints.")
            return logical
        if not isinstance(operating_setpoints, (tuple, list)) or len(operating_setpoints) != 4:
            raise ValueError("Four explicit operating setpoints are required.")
        values = []
        for expected, actual in zip(logical, operating_setpoints):
            if expected is None:
                if actual is not None:
                    raise ValueError("An unselected pair cannot have operating setpoints.")
                values.append(None)
            else:
                if isinstance(actual, bool) or not isinstance(actual, (int, float)) or not math.isfinite(actual):
                    raise ValueError("Selected operating setpoints must be finite numbers.")
                if engine == "legacy" and actual != expected:
                    raise ValueError("Legacy operating setpoints must equal logical targets.")
                values.append(float(actual))
        return tuple(values)

    def _begin(self, now):
        wall = self.clock()
        stamp = self._timestamp(wall if now is None else now)
        if self._last_now is not None and stamp < self._last_now:
            raise InterlockFault("The monotonic control clock moved backwards.")
        self._last_now = float(stamp)
        return float(stamp), wall

    def _after_io(self, stamp, wall):
        return stamp + max(0., self.clock() - wall)

    def _check_stop(self):
        try:
            requested = self.should_stop()
        except Exception as exc:
            raise InterlockFault("The stop callback failed; control is inhibited.") from exc
        if requested:
            raise InterlockInterrupted("Control was interrupted by a stop request.")

    def _call(self, controller, method, *args):
        self._check_stop()
        if method == "set_output_disabled" and len(args) == 2 and args[1] is False:
            channel = args[0]
            if self.output_off_remaining(channel) > 0.:
                raise InterlockFault(f"CH{channel} minimum confirmed OFF interval has not elapsed.")
            if channel == 1:
                if self.operation != "cooling":
                    raise InterlockFault("Compressor cooling is forbidden during experiments.")
                if self.clock() < self.compressor_blocked_until:
                    raise InterlockFault("The compressor restart interval has not elapsed.")
                # An accepted command with lost ACK can still start the motor.
                self._compressor_may_be_active = True
            elif self.operation == "cooling":
                raise InterlockFault("Standalone cooling may enable only CH1.")
            observer = getattr(self, 'native_permission_observer', None)
            if callable(observer):observer(channel, self.clock())
            # A lost enable ACK may still energize the actuator. Fresh OFF proof
            # must establish its next interval; the old clock cannot be reused.
            self._off_since[channel] = None
        try:
            result = getattr(controller, method)(*args)
        except SafeEnableDeferred:
            self._check_stop()
            if method == "set_output_disabled" and len(args) == 2 and args[1] is False and self.operation != "cooling":
                raise
            raise InterlockFault("Unexpected enable deferral outside experiment enable path.")
        except Exception as exc:
            self._check_stop()
            raise InterlockFault(f"Controller {method} failed ({type(exc).__name__}): {exc}") from exc
        self._check_stop()
        return result

    def _read(self, controller):
        return self.observe_outputs(self._call(controller, "read_snapshot"))

    @staticmethod
    def _validate_snapshot(channels):
        if not isinstance(channels, list) or len(channels) != 4:
            raise InterlockFault("The controller must return exactly four channels.")
        for index, channel in enumerate(channels, 1):
            if not isinstance(channel, dict) or channel.get("id") != index or type(channel.get("output_disabled")) is not bool:
                raise InterlockFault("The controller channel identity or disable flag is invalid.")
        return channels

    def _healthy(self, channels, check_sp=True, targets=None, operating_setpoints=None):
        channels = self._validate_snapshot(channels)
        for index, pair in enumerate(self.pairs):
            a, b = (channels[i - 1] for i in (pair.high_channel, pair.low_channel))
            target = pair.target if targets is None else targets[index]
            if self.control_engine == "legacy" or target is not None:
                for channel in (a, b):
                    if not self._valid_reading(channel):
                        raise InterlockFault(f"Channel {channel['id']} has an invalid sensor reading.")
            if not a["output_disabled"] and not b["output_disabled"]:
                raise InterlockFault(f"Both {pair.name} outputs are enabled; mutual exclusion was lost.")
            if self.control_engine != "legacy" and target is None and any(not c["output_disabled"] for c in (a, b)):
                raise InterlockFault(f"An unselected {pair.name} output was enabled.")
            if check_sp and target is not None:
                for channel in (a, b):
                    sp = channel.get("sp")
                    expected = (self.operating_setpoints if operating_setpoints is None else operating_setpoints)[channel["id"] - 1]
                    if isinstance(sp, bool) or not isinstance(sp, (int, float)) or not math.isfinite(sp) or expected is None or abs(sp - expected) > 1e-7:
                        raise InterlockFault(f"The {pair.name} setpoint differs from the armed operating target.")

    @staticmethod
    def _all_disabled(channels, ids=(1, 2, 3, 4)):
        if any(not channels[i - 1]["output_disabled"] for i in ids):
            raise InterlockFault("Output-disable readback was not confirmed.")

    def _fail(self, exc):
        self.armed = False
        self.prepared = False
        self.fault = str(exc)

    def prepare(self, controller, targets, now=None, mode="single", control_engine="legacy", operating_setpoints=None,
                operation="experiment"):
        """Disable all four outputs before the caller changes any SP."""
        try:
            target_values = self._targets(targets)
            operating_values = self._operating_targets(target_values, control_engine, operating_setpoints)
            if mode not in ("single", "hold"):
                raise ValueError("Control mode must be single or hold.")
            if operation not in ("experiment", "cooling"):
                raise ValueError("Unknown control operation.")
            if operation == "cooling" and (mode != "single" or target_values[0] is None or target_values[1] is not None):
                raise ValueError("Standalone cooling needs one temperature target and Single mode.")
            stamp, wall = self._begin(now)
            self._check_stop()
            self.prepared = self.armed = False
            self.control_mode = mode
            self.operation = operation
            previous_engine = self.control_engine
            self.control_engine = control_engine
            self.operating_setpoints = operating_values
            self._temperature_regime_changed(stamp)
            self._suspended_pairs.clear()
            for channel in range(1, 5):
                self._call(controller, "set_output_disabled", channel, True)
            channels = self._read(controller)
            self._all_disabled(channels)
            for pair, target in zip(self.pairs, target_values):
                self._record_off(pair, self._after_io(stamp, wall))
                pair.target = target
                pair.reached = False
                if control_engine == "legacy":
                    pair.control = None
                elif pair.control is None:
                    pair.control = SoftwarePairController(pair.name)
                else:
                    pair.control.reset(preserve_response=True)
                    # A deliberate new Start may retry an inspected actuator.
                    # Keep physical dose/observation history and off deadlines;
                    # polling and live Apply never replenish this retry budget.
                    pair.control.response_model.retry_unconfirmed()
                    if previous_engine != control_engine:
                        pair.control.change_feedback_sensor()
                        pair.control.response_model.fits.clear()
                        if pair.control.response_model.pilot is not None:
                            pair.control.response_model.pilot["identifiable"] = False
                pair.control_direction = 0
                if pair.control is not None and self.mist_hooks is not None:
                    self.mist_hooks.configure_controller(pair.control)
                pair.single_direction = 0
                pair.feedback_channel = None
                pair.feedback_selection_reason = ""
                pair.phase = self._off_phase(pair, self._after_io(stamp, wall))
            self._healthy(channels, check_sp=False)
            self.prepared = True
            self.fault = None
            return channels
        except Exception as exc:
            self._fail(exc)
            raise

    # start intentionally does not write SP or arm; prepare/arm keeps this order explicit.
    start = prepare

    def arm(self, controller, now=None):
        """Verify selected targets, preserving any remaining off interval.

        A first activation has no artificial startup delay. tick may select a
        direction immediately; prior output use still enforces its saved timer.
        """
        try:
            stamp, wall = self._begin(now)
            self._check_stop()
            if not self.prepared or self.fault or self.armed:
                raise InterlockFault("Prepare the disabled controller before arming.")
            channels = self._read(controller)
            self._all_disabled(channels)
            self._healthy(channels)
            for pair in self.pairs:
                self._record_off(pair, self._after_io(stamp, wall))
                self._latch_initial_reached(pair, self._after_io(stamp, wall))
            self.armed = True
            return channels
        except Exception as exc:
            self._fail(exc)
            raise

    def _disable_pair(self, controller, pair, stamp, wall):
        channels_to_disable = (pair.high_channel, pair.low_channel)
        if pair.active_channel == pair.low_channel:
            channels_to_disable = (pair.low_channel, pair.high_channel)
        for channel in channels_to_disable:
            self._call(controller, "set_output_disabled", channel, True)
        channels = self._read(controller)
        self._all_disabled(channels, (pair.high_channel, pair.low_channel))
        self._record_off(pair, self._after_io(stamp, wall))
        if pair.name == "humidity" and self.mist_hooks is not None:
            self.mist_hooks.observe(channels, self._after_io(stamp, wall), transaction="disable")
        self._healthy(channels)
        return channels

    def _enable_pair(self, controller, pair, channel, stamp, wall, channels):
        if self.mist_hooks is not None:
            if self.mist_hooks.before_enable(pair, channel, self._after_io(stamp, wall)) is False:
                pair.phase = "buffer"
                if pair.control is not None:
                    pair.control.diagnostics.update(reason="mist_generation_changed",decision="mist_generation_changed",
                        requested_direction=0,demand=0.,duty=0.,learning=False)
                return channels, False
        previous_possible_activity = pair.may_be_active
        pair.may_be_active = True
        try:
            response = self._call(controller, "set_output_disabled", channel, False)
        except SafeEnableDeferred as deferred:
            if deferred.channel != channel:
                raise InterlockFault("Enable deferral channel does not match the requested channel.")
            channels = self.observe_outputs(deferred.channels)
            if channel == 4 and self.mist_hooks is not None:
                self.mist_hooks.observe(channels, self._after_io(stamp, wall), transaction="enable")
            self._healthy(channels)
            self._all_disabled(channels, (pair.high_channel, pair.low_channel))
            for other in self.pairs:
                self._expected(channels, other)
            self._check_stop()
            pair.may_be_active = previous_possible_activity
            pair.enable_deferred_until = self._after_io(stamp, wall) + 5.
            pair.enable_warning = f"CH{channel} enable was not confirmed; retry deferred."
            pair.phase = "buffer"
            if pair.control is not None:
                pair.control.diagnostics.update(warning=pair.enable_warning, reason="enable_deferred",
                                                decision="enable_deferred", requested_direction=0,
                                                demand=0., duty=0., learning=False,
                                                feedback_integral_learning=False)
            return channels, False
        channels = self._read(controller) if response is None else self.observe_outputs(response)
        self._healthy(channels)
        opposite = pair.low_channel if channel == pair.high_channel else pair.high_channel
        if channels[channel - 1]["output_disabled"] or not channels[opposite - 1]["output_disabled"]:
            raise InterlockFault("Output-enable readback or opposite-channel interlock failed.")
        pair.enable_warning = ""
        if channel == 4 and self.mist_hooks is not None:
            self.mist_hooks.observe(channels, self._after_io(stamp, wall), transaction="enable")
        return channels, True

    def _latch_initial_reached(self, pair, stamp):
        if (self.operation == "cooling" and pair.name == "temperature"
                and pair.target is not None and pair.mean_pv is not None and pair.mean_pv <= pair.target):
            pair.reached = True
        elif (self.operation != "cooling" and self.control_mode == "single" and self.control_engine != "classic" and pair.target is not None
                and pair.mean_pv is not None
                and pair.target - pair.stop_band <= pair.mean_pv <= pair.target + pair.stop_band):
            pair.reached = True
        pair.phase = self._off_phase(pair, stamp)

        if (self.control_mode == "hold" and pair.phase == "idle"
                and pair.mean_pv is not None
                and abs(pair.mean_pv - pair.target) > pair.start_band):
            pair.phase = "ready"

    @staticmethod
    def _changed_names(changed_pairs):
        if not isinstance(changed_pairs, (set, frozenset, list, tuple)):
            raise ValueError("Changed pairs must be temperature/humidity names.")
        names = set(changed_pairs)
        if not names or names - {"temperature", "humidity"}:
            raise ValueError("Select valid changed pair names.")
        return names

    def suspend_pairs(self, controller, changed_pairs, now=None):
        """Confirm changed pairs off before the caller writes their new SP.

        Unchanged pairs retain their active state, target and reach latch. The
        caller keeps its write gate through this method, SP writes and reconfigure.
        """
        try:
            names = self._changed_names(changed_pairs)
            stamp, wall = self._begin(now)
            self._check_stop()
            if not self.armed or self.fault or self._suspended_pairs:
                raise InterlockFault("An armed, unsuspended interlock is required to edit targets.")
            channels = self._read(controller)
            self._healthy(channels)
            for pair in self.pairs:
                self._expected(channels, pair)
            self._suspended_pairs = names
            for pair in self.pairs:
                if pair.name in names:
                    channels = self._disable_pair(controller, pair, stamp, wall)
                for other in self.pairs:
                    self._expected(channels, other)
            return channels
        except Exception as exc:
            self._fail(exc)
            raise

    def reconfigure(self, controller, targets, changed_pairs, now=None, operating_setpoints=None):
        """Verify new paired SP after suspension, then resume with new targets.

        Both groups may be unselected during a recording. This method does not
        enable outputs or restart the unchanged group's reached/off history.
        """
        try:
            names = self._changed_names(changed_pairs)
            target_values = self._targets(targets, allow_empty=True)
            operating_values = self._operating_targets(target_values, self.control_engine, operating_setpoints)
            stamp, wall = self._begin(now)
            self._check_stop()
            if not self.armed or self.fault or names != self._suspended_pairs:
                raise InterlockFault("Suspend exactly the changed pairs before reconfiguring.")
            actual_changes = {pair.name for pair, target in zip(self.pairs, target_values)
                              if target != pair.target}
            if actual_changes != names:
                raise ValueError("Changed pairs must exactly match the modified targets.")
            for index, pair in enumerate(self.pairs):
                if pair.name not in names and operating_values[index * 2:index * 2 + 2] != self.operating_setpoints[index * 2:index * 2 + 2]:
                    raise ValueError("Unchanged pairs must retain their operating setpoints.")
            channels = self._read(controller)
            self._healthy(channels, targets=target_values, operating_setpoints=operating_values)
            for pair in self.pairs:
                if pair.name in names:
                    self._all_disabled(channels, (pair.high_channel, pair.low_channel))
                else:
                    self._expected(channels, pair)
            for pair, target in zip(self.pairs, target_values):
                if pair.name in names:
                    self._record_off(pair, self._after_io(stamp, wall))
                    pair.target = target
                    pair.reached = False
                    pair.single_direction = 0
                    pair.control_direction = 0
                    pair.feedback_channel = None
                    pair.feedback_selection_reason = ""
                    pair.enable_warning = ""
                    if pair.control is not None:
                        pair.control.reset(preserve_response=True)
                    self._latch_initial_reached(pair, self._after_io(stamp, wall))
            self.operating_setpoints = operating_values
            if "temperature" in names:
                self._temperature_regime_changed(stamp)
            self._suspended_pairs.clear()
            return channels
        except Exception as exc:
            self._fail(exc)
            raise

    def _expected(self, channels, pair):
        enabled = [i for i in (pair.high_channel, pair.low_channel) if not channels[i-1]["output_disabled"]]
        if pair.target is None and enabled:
            raise InterlockFault(f"An unselected {pair.name} output was enabled.")
        if enabled and enabled != [pair.active_channel]:
            raise InterlockFault(f"An unexpected {pair.name} output was enabled.")
        return enabled

    def _output_authority(self, pair, channels, active, output):
        """Explain local firmware inhibition without mistaking it for failure.

        At P=0 a disabled internal hysteresis latch cannot restart above SP-HY
        for heating/humidifying, or below SP+HY for cooling/drying. Only classify
        a zero-output *enabled* channel; a software-disabled channel is normal.
        """
        detail = dict(output_block_reason=None, authority_limited=False,
                      authority_margin=None, local_output_pv=None,
                      local_operating_sp=None, local_hysteresis=None)
        if active is None:
            return detail
        channel = channels[active - 1]
        direction = 1 if active == pair.low_channel else -1
        pv, sp = channel["pv"], self.operating_setpoints[active - 1]
        hy = channel.get("parameters", {}).get("hy")
        valid_hy = (not isinstance(hy, bool) and isinstance(hy, (int, float))
                    and math.isfinite(hy) and hy >= 0)
        # A missing HY cannot establish the intermediate hysteresis band, but
        # being beyond SP itself still establishes a local ceiling/floor.
        boundary = sp - direction * (hy if valid_hy else 0.)
        margin = (direction * (boundary - pair.target)
                  - direction * (pv - pair.mean_pv)
                  if self.control_engine == "software" and pair.mean_pv is not None else
                  direction * (boundary - pair.target))
        detail.update(authority_margin=margin, authority_limited=margin <= 0.,
                      local_output_pv=pv, local_operating_sp=sp,
                      local_hysteresis=hy if valid_hy else None)
        if not channel["output_disabled"] and output <= 0:
            detail["output_block_reason"] = ("device_ceiling" if direction * (pv - boundary) >= -1e-7
                                              else "not_responding")
        return detail

    _allocation_fields = ("integral", "credit", "credit_direction", "direction_credits")

    @classmethod
    def _restore_allocation(cls, control, state):
        # Directional debit and its selector belong to the same transaction as
        # scalar credit. Older hot-loaded policies may not have these fields.
        for key in cls._allocation_fields:
            if key in state:
                setattr(control, key, copy.deepcopy(state[key]))
            elif hasattr(control, key):
                delattr(control, key)
        control.diagnostics.update(integral=control.integral, pulse_credit_s=control.credit)

    def _tick_software_pair(self, controller, pair, channels, stamp, wall):
        active = pair.active_channel
        if active is None and pair.enable_deferred_until:
            feedback = (channels[pair.feedback_channel - 1]["pv"]
                        if self.control_engine == "classic" and pair.feedback_channel is not None
                        else pair.mean_pv)
            if stamp < pair.enable_deferred_until:
                if pair.name == "humidity" and hasattr(pair.control.response_model, "observe_environment"):
                    pair.control.response_model.observe_environment(stamp, self.pairs[0].mean_pv)
                pair.control.observe_idle(stamp, feedback, self._identification_allowed(pair))
                pair.phase = "buffer"
                pair.control.diagnostics.update(warning=pair.enable_warning, reason="enable_deferred",
                                                decision="enable_deferred", requested_direction=0,
                                                demand=0., duty=0., learning=False,
                                                feedback_integral_learning=False)
                return channels
            # step consumes this fresh sample at zero elapsed time, even if no
            # polls ran during the pause. No deferred interval accrues credit/I.
            pair.control.last_time, pair.control.last_pv = stamp, feedback
            pair.enable_warning = ""
            pair.enable_deferred_until = 0.
        direction = -1 if active == pair.high_channel else 1 if active == pair.low_channel else 0
        feedback_channel = None
        feedback = pair.mean_pv
        conflict = False
        selected_direction = direction or pair.control_direction
        heat_only = pair.name == "temperature" and self.operation == "experiment"
        if self.control_engine == "classic":
            high_pv, low_pv = channels[pair.high_channel - 1]["pv"], channels[pair.low_channel - 1]["pv"]
            band = .1 if pair.name == "temperature" else .2
            lower_requested = high_pv > pair.target + band
            raise_requested = low_pv < pair.target - band
            conflict = lower_requested and raise_requested
            if heat_only:
                # Classic still controls from CH2's own sensor; unavailable
                # compressor feedback cannot strand a legitimate heating request.
                lower_requested = False
                selected_direction = 1
                pair.control_direction = 1
                pair.feedback_selection_reason = "heating_only_experiment"
            if not selected_direction:
                if conflict:
                    lower_error = abs(high_pv - pair.target)
                    raise_error = abs(low_pv - pair.target)
                    # Select the locally closest reachable target, never the
                    # pair mean. Exact ties raise first. Retain this decision
                    # through off intervals rather than flip between sensors.
                    selected_direction = 1 if raise_error <= lower_error else -1
                    pair.feedback_selection_reason = ("equal_local_error_raise_first" if abs(raise_error - lower_error) <= 1e-9
                                                      else "nearest_local_target")
                    pair.control_direction = selected_direction
                elif not (lower_requested or raise_requested) and self.control_mode == "hold":
                    pair.phase = "idle"
                    reason = "within_local_bands"
                    pair.control.diagnostics = dict(
                        decision=reason, reason=reason,
                        feedback_basis="channel", feedback_channel=None, feedback_pv=None,
                        sensor_direction_conflict=False, feedback_conflict=False, warning="",
                        requested_direction=0, demand=0., duty=0., response_status="provisional", response_samples=0)
                    return channels
                elif not (lower_requested or raise_requested):
                    # Both appropriate local inequalities are already met.
                    # Single completion is attributed to one actual local PV,
                    # never to a fictional pair-average target crossing.
                    selected_direction = (1 if abs(low_pv - pair.target) <= abs(high_pv - pair.target) else -1)
                    pair.feedback_selection_reason = "local_direction_already_satisfied"
                    pair.single_direction = selected_direction
                    pair.control_direction = selected_direction
                else:
                    selected_direction = -1 if lower_requested else 1
                    pair.feedback_selection_reason = "only_local_request"
            feedback_channel = pair.low_channel if selected_direction > 0 else pair.high_channel
            feedback = channels[feedback_channel - 1]["pv"]
            previous_feedback = pair.feedback_channel
            if previous_feedback is not None and previous_feedback != feedback_channel:
                offset = feedback - channels[previous_feedback - 1]["pv"]
                pair.control.change_feedback_sensor(offset)
            pair.feedback_channel = feedback_channel
        feedback_details = dict(feedback_basis="channel" if self.control_engine == "classic" else "pair_mean",
                                feedback_channel=feedback_channel, feedback_pv=feedback,
                                sensor_direction_conflict=conflict, feedback_conflict=conflict,
                                feedback_selection_reason=pair.feedback_selection_reason)
        if (heat_only and self.control_mode == "single" and not pair.single_direction
                and feedback > pair.target + pair.stop_band):
            # A lower Single target is approached passively. Preserve its
            # crossing direction even when one sample skips the narrow band.
            pair.single_direction = -1
        output = channels[active - 1].get("output", 0.) if active else 0.
        if isinstance(output, bool) or not isinstance(output, (int, float)) or not math.isfinite(output):
            raise InterlockFault("Reported output must be finite for software control.")
        if self.control_mode == "single":
            completion_direction = direction or pair.single_direction
            reached = (abs(feedback - pair.target) <= pair.stop_band or
                       completion_direction > 0 and feedback >= pair.target - pair.stop_band or
                       completion_direction < 0 and feedback <= pair.target + pair.stop_band)
            if pair.reached or reached:
                if active is not None:
                    channels = self._disable_pair(controller, pair, stamp, wall)
                pair.reached, pair.phase = True, "reached"
                pair.control.diagnostics.update(feedback_details, requested_direction=0,
                                                decision="target_reached", reason="target_reached")
                return channels
        identification_allowed = self._identification_allowed(pair)
        authority = self._output_authority(pair, channels, active, output)
        if pair.name == "humidity" and hasattr(pair.control.response_model, "observe_environment"):
            pair.control.response_model.observe_environment(stamp, self.pairs[0].mean_pv)
        pair.control.diagnostics.pop("minimum_output_off_channel", None)
        if active is None and stamp < pair.blocked_until:
            pair.control.observe_idle(stamp, feedback, identification_allowed)
            pair.phase = "buffer"
            pair.control.diagnostics.update(feedback_details, reason="minimum_output_off",
                decision="minimum_output_off", requested_direction=0, demand=0., duty=0.,
                learning=False, feedback_integral_learning=False)
            return channels
        allocation_before = {key: copy.deepcopy(getattr(pair.control, key))
                             for key in self._allocation_fields if hasattr(pair.control, key)}
        decision = pair.control.step(now=stamp, pv=feedback, target=pair.target,
                                     active_direction=direction, reported_output=float(output),
                                     mode=self.control_mode, identification_allowed=identification_allowed,
                                     output_block_reason=authority["output_block_reason"])
        pair.control.diagnostics.update(feedback_details, **authority,
                                        identification_allowed=decision.get("effective_identification_allowed",identification_allowed),
                                        temperature_trend_per_s=self._temperature_gate["trend_per_s"],
                                        temperature_trend_span_s=self._temperature_gate["span_s"],
                                        identification_gate_reason=(decision.get("learning_gate_reason") or
                                            ("selected_temperature" if pair.name == "temperature" else self._temperature_gate["reason"])))
        demand_channel = (pair.low_channel if decision.get("demand", 0.) > 0. else
                          pair.high_channel if decision.get("demand", 0.) < 0. else None)
        if active is None and demand_channel is not None and self.output_off_remaining(demand_channel, self._after_io(stamp, wall)) > 0.:
            # Include sub-threshold demand: waiting for pulse credit must not
            # accumulate an unpaid dose while this physical output is blocked.
            self._restore_allocation(pair.control, allocation_before)
            pair.control.diagnostics.update(reason="minimum_output_off", decision="minimum_output_off",
                requested_direction=0, demand=0., duty=0., learning=False, feedback_integral_learning=False,
                minimum_output_off_channel=demand_channel)
            pair.phase = "buffer"
            return channels
        if conflict and not pair.control.diagnostics.get("warning"):
            pair.control.diagnostics["warning"] = f"Local sensors disagree; control follows CH{feedback_channel}"
        if authority["authority_limited"] and not pair.control.diagnostics.get("warning"):
            pair.control.diagnostics["warning"] = "Local output authority is limited; recheck the operating profile"
        requested = decision["requested_direction"]
        if self.control_engine == "classic" and conflict and pair.control_direction and requested == -pair.control_direction:
            requested = 0
            pair.control.diagnostics.update(requested_direction=0, decision="sensor_direction_conflict",
                                            reason="sensor_direction_conflict", warning="Channel sensors request opposite directions")
        if (self.control_engine == "classic" and active is None and requested
                and requested != pair.control_direction
                and not (raise_requested if requested > 0 else lower_requested)):
            requested = 0
            pair.control.diagnostics.update(requested_direction=0, decision="opposite_sensor_in_band",
                                            reason="opposite_sensor_in_band")
        if (self.control_engine == "classic" and active is None and requested
                and (pair.low_channel if requested > 0 else pair.high_channel) != feedback_channel):
            # Re-evaluate demand using the destination channel on the next poll.
            # A stale-source error must never directly start the other actuator.
            destination = pair.low_channel if requested > 0 else pair.high_channel
            destination_pv = channels[destination - 1]["pv"]
            pair.control.change_feedback_sensor(destination_pv - channels[feedback_channel - 1]["pv"])
            pair.control_direction = requested
            pair.feedback_channel = destination
            pair.control.diagnostics.update(requested_direction=0, decision="switch_feedback",
                                            reason="switch_feedback", feedback_channel=destination,
                                            feedback_pv=destination_pv)
            pair.phase = "buffer" if stamp < pair.blocked_until else "idle"
            return channels
        desired = pair.low_channel if requested > 0 else pair.high_channel if requested < 0 else None
        if heat_only and desired == 1:
            desired = None
            pair.control.diagnostics.update(requested_direction=0, decision="passive_cooling",
                                            reason="passive_cooling")
        if active is not None:
            if desired != active:
                return self._disable_pair(controller, pair, stamp, wall)
            return channels
        if stamp < pair.blocked_until:
            pair.phase = "buffer"
            return channels
        pair.phase = "idle"
        if desired is None:
            return channels
        if self.output_off_remaining(desired, self._after_io(stamp, wall)) > 0.:
            self._restore_allocation(pair.control, allocation_before)
            pair.control.diagnostics.update(reason="minimum_output_off", decision="minimum_output_off",
                requested_direction=0, demand=0., duty=0., learning=False, feedback_integral_learning=False,
                minimum_output_off_channel=desired)
            pair.phase = "buffer"
            return channels
        self._all_disabled(channels, (pair.high_channel, pair.low_channel))
        self._check_stop()
        channels, enabled = self._enable_pair(controller, pair, desired, stamp, wall, channels)
        if not enabled:
            if pair.control.diagnostics.get("decision")=="mist_generation_changed":
                self._restore_allocation(pair.control,allocation_before)
            return channels
        pair.active_channel = desired
        pair.control_direction = requested
        if self.control_mode == "single":
            pair.single_direction = requested
        pair.phase = pair.high_phase if desired == pair.high_channel else pair.low_phase
        enabled_at = self._after_io(stamp, wall)
        pair.control.transition(requested, enabled_at,
                                reported_output=channels[desired - 1].get("output", 0.))
        if self.mist_hooks is not None:
            self.mist_hooks.bind_enabled(pair, desired, enabled_at)
        return channels

    def _tick_standalone_cooling(self, controller, channels, stamp, wall):
        """One continuous compressor run, never a duty-controlled experiment.

        Reaching the target ends this operation. Stop and safety faults can end
        it immediately; every observed/attempted start earns the full off timer.
        """
        pair = self.pairs[0]
        self._all_disabled(channels, (2, 3, 4))
        feedback = pair.mean_pv
        output = channels[0].get("output", 0.)
        if not isinstance(output, (int, float)) or isinstance(output, bool) or not math.isfinite(output):
            raise InterlockFault("Compressor output readback must be finite.")
        if pair.active_channel == 1 and output > 0:
            self._compressor_reported_running = True
        if pair.active_channel == 1 and self._compressor_reported_running and output <= 0:
            channels = self._disable_pair(controller, pair, stamp, wall)
            pair.reached, pair.phase = True, "reached"
            self.cooling_end_reason = "compressor_output_stopped"
            return channels
        if pair.reached or feedback <= pair.target:
            if pair.active_channel is not None:
                channels = self._disable_pair(controller, pair, stamp, wall)
            pair.reached, pair.phase = True, "reached"
            self.cooling_end_reason = "cooling_complete"
            return channels
        if pair.active_channel == 1:
            pair.phase = "cooling"
            return channels
        if (stamp < self.compressor_blocked_until
                or self.output_off_remaining(1, self._after_io(stamp, wall)) > 0.):
            pair.phase = "buffer"
            return channels
        self._all_disabled(channels)
        pair.may_be_active = True
        response = self._call(controller, "set_output_disabled", 1, False)
        channels = self._read(controller) if response is None else self.observe_outputs(response)
        self._healthy(channels)
        self._all_disabled(channels, (2, 3, 4))
        if channels[0]["output_disabled"]:
            raise InterlockFault("Compressor output-enable readback was not confirmed.")
        pair.active_channel, pair.phase = 1, "cooling"
        if channels[0].get("output", 0.) > 0:
            self._compressor_reported_running = True
        pair.control_direction = pair.single_direction = -1
        return channels

    def tick(self, controller, now=None):
        """Read, enforce mutual exclusion, and make at most one transition per pair."""
        try:
            stamp, wall = self._begin(now)
            self._check_stop()
            if not self.armed or self.fault or self._suspended_pairs:
                raise InterlockFault("The interlock is not armed; no output may be enabled.")
            channels = self._read(controller)
            self._healthy(channels)
            provider = getattr(self, "native_context_provider", None)
            token = provider(channels, self._after_io(stamp, wall)) if callable(provider) else None
            for pair in self.pairs:
                if pair.control is not None:
                    pair.control.native_context_attestation = token
            self._observe_temperature_trend(stamp)
            # Validate both pairs before allowing a transition in either one.
            for pair in self.pairs:
                self._expected(channels, pair)
            if self.operation == "cooling":
                return self._tick_standalone_cooling(controller, channels, stamp, wall)
            for pair in self.pairs:
                if pair.target is None:
                    self._all_disabled(channels, (pair.high_channel, pair.low_channel))
                    if pair.control is not None:
                        feedback_id = pair.low_channel if pair.control_direction >= 0 else pair.high_channel
                        feedback = channels[feedback_id - 1]["pv"] if self.control_engine == "classic" else pair.mean_pv
                        pair.control.observe_idle(stamp, feedback, self._identification_allowed(pair))
                    continue
                if self.control_engine != "legacy":
                    managed=getattr(self,'native_managed_pair_tick',None)
                    result=managed(controller,pair,channels,stamp,wall) if callable(managed) else None
                    channels = (self._tick_software_pair(controller, pair, channels, stamp, wall)
                                if result is None else result)
                    for other in self.pairs:
                        self._expected(channels, other)
                    continue
                mean = pair.mean_pv
                enabled = self._expected(channels, pair)
                if pair.active_channel is not None:
                    reached = (
                            (pair.active_channel == pair.high_channel and mean <= pair.target + pair.stop_band) or
                            (pair.active_channel == pair.low_channel and mean >= pair.target - pair.stop_band))
                    if not enabled or reached:
                        channels = self._disable_pair(controller, pair, stamp, wall)
                        if self.control_mode == "single" and reached:
                            pair.reached = True
                            pair.phase = "reached"
                    continue
                self._all_disabled(channels, (pair.high_channel, pair.low_channel))
                if self.control_mode == "single":
                    self._latch_initial_reached(pair, self._after_io(stamp, wall))
                    if pair.name == "temperature":
                        if not pair.single_direction and mean > pair.target + pair.stop_band:
                            pair.single_direction = -1
                        elif pair.single_direction < 0 and mean <= pair.target + pair.stop_band:
                            pair.reached, pair.phase = True, "reached"
                    if pair.reached:
                        continue
                if stamp < max(pair.blocked_until, pair.enable_deferred_until):
                    pair.phase = "buffer"
                    continue
                pair.enable_warning = ""
                pair.enable_deferred_until = 0.
                pair.phase = "idle"
                start_band = pair.stop_band if self.control_mode == "single" else pair.start_band
                desired = (pair.high_channel if mean > pair.target + start_band else
                           pair.low_channel if mean < pair.target - start_band else None)
                if pair.name == "temperature" and desired == 1:
                    pair.phase = "passive_cooling"
                    continue
                if desired is None:
                    continue
                if self.output_off_remaining(desired, self._after_io(stamp, wall)) > 0.:
                    pair.phase = "buffer"
                    continue
                # Both disable flags have been freshly read. No enable is sent
                # until the opposite channel is confirmed disabled.
                self._check_stop()
                # The device may accept enable even if its ACK/readback fails.
                # Record the attempt before entering the controller transaction.
                channels, enabled = self._enable_pair(controller, pair, desired, stamp, wall, channels)
                if not enabled:
                    continue
                pair.active_channel = desired
                pair.phase = pair.high_phase if desired == pair.high_channel else pair.low_phase
                for other in self.pairs:
                    self._expected(channels, other)
            return channels
        except Exception as exc:
            self._fail(exc)
            raise

    def snapshot(self, now=None):
        """UI state only; never accesses the controller."""
        stamp = self.clock() if now is None else now
        selected = [pair for pair in self.pairs if pair.target is not None]
        result = dict(armed=self.armed, prepared=self.prepared, fault=self.fault, deadtime_s=self.deadtime_s,
                      operation=self.operation,
                      control_mode=self.control_mode,
                      control_engine=self.control_engine, operating_setpoints=list(self.operating_setpoints),
                      completed=self.control_mode == "single" and bool(selected) and all(pair.reached for pair in selected))
        for pair in self.pairs:
            output_wait = 0.
            startup_wait = 0.
            feedback_wait = 0.
            if (self.armed and pair.phase == "buffer" and pair.active_channel is None
                    and pair.target is not None and pair.control is not None):
                diagnostic = pair.control.diagnostics
                remaining = diagnostic.get("native_startup_remaining_s")
                if (diagnostic.get("decision") == "native_prior_history_coast"
                        and not isinstance(remaining, bool) and isinstance(remaining, (int, float))
                        and math.isfinite(remaining) and remaining >= 0.):
                    startup_wait = remaining
                decision = diagnostic.get("decision")
                if decision in ("minimum_dwell", "tracking_headroom_wait"):
                    duration = diagnostic.get("preferred_off_s" if decision == "tracking_headroom_wait" else "min_dwell_s")
                    elapsed = diagnostic.get("off_dwell_s")
                    if all(not isinstance(v, bool) and isinstance(v, (int, float))
                           and math.isfinite(v) and v >= 0. for v in (duration, elapsed)):
                        feedback_wait = max(0., duration-elapsed)
            if pair.phase == "buffer" and pair.active_channel is None and pair.target is not None:
                feedback = (pair.control.diagnostics.get("feedback_pv", pair.mean_pv)
                            if pair.control is not None and self.control_engine == "classic" else pair.mean_pv)
                channel = (pair.low_channel if feedback is not None and feedback < pair.target else
                           pair.high_channel if feedback is not None and feedback > pair.target else None)
                if pair.name == "temperature" and self.operation == "experiment":
                    channel = pair.low_channel
                if pair.control is not None:
                    channel = pair.control.diagnostics.get("minimum_output_off_channel", channel)
                if channel is not None:
                    output_wait = self.output_off_remaining(channel, stamp)
            result[pair.name] = dict(
                phase=pair.phase, remaining_s=max(output_wait, startup_wait, feedback_wait, 0., (self.compressor_blocked_until if self.operation == "cooling" and pair.name == "temperature" else max(pair.blocked_until, pair.enable_deferred_until))-stamp) if pair.phase == "buffer" else 0.,
                target=pair.target, active_channel=pair.active_channel,
                reached=pair.reached,
                may_be_active=pair.may_be_active,
                mean_pv=pair.mean_pv, sensor_difference=pair.sensor_difference,
                difference_warning=pair.difference_warning, warning=pair.enable_warning,
                control=(dict(pair.control.diagnostics, **({"warning": pair.enable_warning} if pair.enable_warning else {}))
                         if pair.control is not None else ({"warning": pair.enable_warning} if pair.enable_warning else {})),
                thresholds=dict(start_band=pair.stop_band if self.control_mode == "single" else pair.start_band,
                                stop_band=pair.stop_band, hold_start_band=pair.start_band,
                                sensor_difference_warning=pair.max_difference,
                                max_sensor_difference=pair.max_difference),
            )
        return result
