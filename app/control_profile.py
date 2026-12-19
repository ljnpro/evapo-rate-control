"""Pure planning for verified device profiles; no I/O or output commands.

Software control keeps the user's paired targets separate from fixed actuator
setpoints. The latter provide bounded authority to the software duty controller.
Only SP and HY may be changed; the complete original HY baseline is retained in
durable run metadata before the first write. Classic and Software use the same
actuator profile; only their control-feedback source differs.
"""
from __future__ import annotations

import copy
from decimal import Decimal, ROUND_CEILING
import hashlib
import json
import math


PROFILE_VERSION = "bounded-actuator-profile-v1"
SOFTWARE_HYSTERESIS = {"temperature": .1, "humidity": .2}
PROFILE_LIMITS = {
    "temperature": dict(minimum=1., maximum=2., working_band=.5),
    "humidity": dict(minimum=5., maximum=8., working_band=1.),
}
PAIRS = (("temperature", 0), ("humidity", 2))


class ProfileError(ValueError):
    """A profile cannot be established without guessing; do not mutate hardware."""


def finite(value):
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def device_identity(channels, mode, address):
    if len(channels) != 4 or any(c.get("id") != i for i, c in enumerate(channels, 1)):
        raise ProfileError("Four identified channels are required to plan a control profile")
    # Exclude readings, SP and HY. A different COM number does not identify a
    # different controller, so moving the adapter cannot lose its HY baseline.
    untouched = [dict(decimals=c.get("decimals"), parameters={
        key: value for key, value in sorted(c.get("parameters", {}).items()) if key not in ("sp", "hy")
    }) for c in channels]
    encoded = json.dumps(untouched, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return dict(mode=mode, model=104, address=address,
                parameter_fingerprint=hashlib.sha256(encoded).hexdigest())


def _four_numbers(values, label):
    if not isinstance(values, list) or len(values) != 4 or not all(finite(v) for v in values):
        raise ProfileError(f"The saved {label} is incomplete; original settings cannot be inferred")
    return [float(value) for value in values]


def _close(a, b):
    return abs(a - b) < 1e-8


def restoration_is_verified(profile, restoration=None):
    """A status label alone is not proof that the original profile was restored."""
    result = profile.get("restoration") if restoration is None else restoration
    if (not isinstance(result, dict) or result.get("status") != "restored"
            or result.get("output_disable_confirmed") is not True):
        return False
    try:
        original = _four_numbers(profile.get("original_hysteresis"), "original HY profile")
        setpoints = _four_numbers(profile.get("restore_setpoints"), "restored SP profile")
        channels = result.get("readback")
        if (not isinstance(channels, list) or len(channels) != 4
                or any(not isinstance(c, dict) or c.get("id") != i + 1 or c.get("output_disabled") is not True for i, c in enumerate(channels))):
            return False
        identity = profile["identity"]
        if device_identity(channels, identity["mode"], identity["address"]) != identity:
            return False
        return all(finite(c.get("sp")) and _close(c["sp"], setpoints[i])
                   and finite(c.get("parameters", {}).get("hy"))
                   and _close(c["parameters"]["hy"], original[i]) for i, c in enumerate(channels))
    except (KeyError, TypeError, ValueError):
        return False


def validate_history_profile(profile, identity, observed_hysteresis, *, allow_rebaseline=False):
    """Accept a verified profile, or a recoverable interrupted write intent."""
    if profile.get("version") != PROFILE_VERSION:
        raise ProfileError("Controller configuration differs from its saved control profile; review the original HY settings before starting")
    if profile.get("status") not in ("planned", "verified") or profile.get("control_engine") not in ("legacy", "classic", "software"):
        raise ProfileError("The saved control-profile state is unrecognized; original settings cannot be inferred")
    sequence = profile.get("sequence", 0)
    if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 0:
        raise ProfileError("The saved control-profile sequence is invalid")
    original = _four_numbers(profile.get("original_hysteresis"), "original HY profile")
    expected = _four_numbers(profile.get("hysteresis"), "HY profile")
    prior = _four_numbers(profile.get("previous_hysteresis"), "pre-write HY profile")
    if profile.get("identity") != identity:
        previous_identity = profile.get("identity") if isinstance(profile.get("identity"), dict) else {}
        same_device_family = all(previous_identity.get(key) == identity.get(key) for key in ("mode", "model", "address"))
        if not (allow_rebaseline and same_device_family and restoration_is_verified(profile)
                and all(_close(actual, saved) for actual, saved in zip(observed_hysteresis, original))):
            raise ProfileError("Controller configuration differs from its saved control profile; a verified restoration and unchanged original HY are required before adopting a new baseline")
    for index, actual in enumerate(observed_hysteresis):
        allowed = [expected[index]] if profile.get("status") == "verified" else [prior[index], expected[index]]
        # The initial durable plan authorizes an off-only restoration. A crash
        # can occur after a successful HY restore but before its result is saved.
        # Accept exactly the saved original too, never an arbitrary third value.
        if profile.get("restore_on_stop") is True:
            allowed.append(original[index])
        if not any(_close(actual, value) for value in allowed):
            raise ProfileError(f"CH{index + 1} HY changed outside this software; current {actual:g} does not match its saved profile. No settings were written")
    return original


def _precision(channel):
    decimals = channel.get("decimals")
    if isinstance(decimals, bool) or not isinstance(decimals, int) or not 0 <= decimals <= 3:
        raise ProfileError(f"CH{channel.get('id')} has unsupported decimal precision")
    return decimals, Decimal(1).scaleb(-decimals)


def _validate_number(channel, value, *, hysteresis=False):
    decimals, step = _precision(channel)
    scaled = Decimal(str(value)) / step
    if scaled != scaled.to_integral_value():
        raise ProfileError(f"CH{channel['id']} cannot represent the planned {'HY' if hysteresis else 'SP'} at its current precision")
    if hysteresis:
        if not 1 <= int(scaled) <= 1000:
            raise ProfileError(f"CH{channel['id']} HY is outside the controller's supported range")
        return
    params = channel.get("parameters", {})
    lower, upper = params.get("psl"), params.get("psh")
    if not finite(lower) or not finite(upper) or lower > upper:
        raise ProfileError(f"CH{channel['id']} has invalid current SP limits")
    if channel["id"] > 2:
        lower, upper = max(0., lower), min(100., upper)
    if not -1999 <= int(scaled) <= 9999 or not lower <= value <= upper:
        raise ProfileError(f"CH{channel['id']} needs operating SP {value:g}, outside {lower:g}–{upper:g}. Choose a target with sufficient actuator headroom")


def plan_profile(channels, logical_targets, engine, *, mode, address,
                 previous_profile=None, changed_pairs=None):
    """Return a serializable, complete plan before any output or parameter write.

    ``changed_pairs`` denotes a live Apply. Every unchanged pair retains exactly
    its previous actuator SP and HY. A new Start (None) recomputes selected pairs
    with identical hardware profiles for Classic and Software. Internal legacy
    compatibility preserves current HY and writes only the logical SP.
    """
    if engine not in ("legacy", "classic", "software"):
        raise ProfileError("Choose Classic or Software control")
    if len(logical_targets) != 4 or logical_targets[0] != logical_targets[1] or logical_targets[2] != logical_targets[3]:
        raise ProfileError("Each sensor pair must share one logical target")
    if any(value is not None and not finite(value) for value in logical_targets):
        raise ProfileError("Logical targets must be finite")
    identity = device_identity(channels, mode, address)
    current_hy = _four_numbers([c.get("parameters", {}).get("hy") for c in channels], "current HY profile")
    original = (validate_history_profile(previous_profile, identity, current_hy, allow_rebaseline=changed_pairs is None)
                if previous_profile else list(current_hy))
    adopted_baseline = bool(previous_profile and previous_profile.get("identity") != identity)
    for channel, value in zip(channels, original):
        _validate_number(channel, value, hysteresis=True)
    changed = {name for name, _ in PAIRS} if changed_pairs is None else set(changed_pairs)
    if changed - {name for name, _ in PAIRS}:
        raise ProfileError("Unknown control group")
    if changed_pairs is not None and previous_profile is None:
        raise ProfileError("Live target changes require the existing durable control profile")
    if changed_pairs is not None and previous_profile.get("control_engine") != engine:
        raise ProfileError("Stop the run before changing its control engine")
    operating = copy.deepcopy(previous_profile["operating_setpoints"]) if changed_pairs is not None else [None] * 4
    retained_sp = (list(previous_profile["retained_setpoints"]) if changed_pairs is not None
                   else [float(channel["sp"]) for channel in channels])
    hysteresis = list(current_hy)
    headroom = copy.deepcopy(previous_profile.get("headroom", {})) if changed_pairs is not None else {}
    authority = copy.deepcopy(previous_profile.get("authority", {})) if changed_pairs is not None else {}
    restore_sp = (list(previous_profile["restore_setpoints"]) if changed_pairs is not None
                  else [float(channel["sp"]) for channel in channels])
    accepted_restore_sp = list(restore_sp)
    for name, offset in PAIRS:
        if name not in changed:
            continue
        target = logical_targets[offset]
        if target is None:
            operating[offset:offset + 2] = [None, None]
            headroom[name] = None
            authority[name] = None
            continue
        accepted_restore_sp[offset:offset + 2] = [float(target)] * 2
        if engine == "legacy":
            operating[offset:offset + 2] = [float(target)] * 2
            retained_sp[offset:offset + 2] = [float(target)] * 2
            headroom[name] = 0.
            authority[name] = None
            continue
        pair = channels[offset:offset + 2]
        for relative, channel in enumerate(pair):
            params = channel.get("parameters", {})
            if params.get("p") != 0 or params.get("cool") != (1 if relative == 0 else 0):
                raise ProfileError(f"Optimized control requires CH{channel['id']} P=0 and its existing {'cooling/drying' if relative == 0 else 'heating/humidifying'} direction. PID and direction are never changed automatically")
            if not finite(channel.get("pv")) or channel.get("sensor_error"):
                raise ProfileError("Valid sensor readings are required to calculate actuator headroom")
            _validate_number(channel, SOFTWARE_HYSTERESIS[name], hysteresis=True)
        step = max(_precision(c)[1] for c in pair)
        limits = PROFILE_LIMITS[name]
        half_gap = abs(Decimal(str(pair[0]["pv"])) - Decimal(str(pair[1]["pv"]))) / 2
        needed = half_gap + Decimal(str(limits["working_band"])) + Decimal(str(SOFTWARE_HYSTERESIS[name])) + max(step, Decimal("0.1"))
        needed_margin = max(Decimal(str(limits["minimum"])), (needed / step).to_integral_value(rounding=ROUND_CEILING) * step)
        margin = min(needed_margin, Decimal(str(limits["maximum"])))
        authority[name] = dict(needed_headroom=float(needed_margin), applied_headroom=float(margin),
                               sensor_difference=float(half_gap * 2), authority_limited=margin < needed_margin)
        desired = [float(Decimal(str(target)) - margin), float(Decimal(str(target)) + margin)]
        for channel, value in zip(pair, desired):
            _validate_number(channel, value)
        operating[offset:offset + 2] = desired
        retained_sp[offset:offset + 2] = desired
        hysteresis[offset:offset + 2] = [SOFTWARE_HYSTERESIS[name]] * 2
        headroom[name] = float(margin)
    for channel, value in zip(channels, hysteresis):
        _validate_number(channel, value, hysteresis=True)
    warnings = [f"{name.title()} sensor gap limits control; the actual hold band may be wider."
                for name, _ in PAIRS if authority.get(name) and authority[name]["authority_limited"]]
    return dict(version=PROFILE_VERSION, status="planned", control_engine=engine,
                feedback_basis="channel" if engine == "classic" else "pair_mean",
                identity=identity, logical_targets=list(logical_targets),
                original_hysteresis=original, previous_hysteresis=current_hy,
                hysteresis=hysteresis, operating_setpoints=operating, retained_setpoints=retained_sp, headroom=headroom,
                authority=authority, authority_limited=bool(warnings), warnings=warnings,
                sequence=(previous_profile.get("sequence", 0) if previous_profile else 0) + 1,
                restore_on_stop=engine != "legacy",
                restore_setpoints=accepted_restore_sp if changed_pairs is not None else restore_sp,
                accepted_restore_setpoints=accepted_restore_sp,
                baseline_adoption=(dict(reason="verified_restore_then_panel_parameter_change",
                                         previous_identity=copy.deepcopy(previous_profile["identity"]),
                                         previous_run_id=previous_profile.get("run_id"),
                                         verified_restoration_at=previous_profile["restoration"].get("completed_at"))
                                   if adopted_baseline else None),
                original_run_id=previous_profile.get("original_run_id") if previous_profile and not adopted_baseline else None,
                parent_run_id=previous_profile.get("run_id") if previous_profile else None,
                changed_hysteresis_channels=[i + 1 for i, (old, new) in enumerate(zip(current_hy, hysteresis)) if not _close(old, new)])


def plan_cooling_profile(channels, target, *, mode, address, previous_profile=None):
    """An isolated one-shot compressor profile, with no fine HY cycling.

    Preserve every original/current hysteresis and restore all SP afterwards.
    The internal cooling threshold stays below the mean target even allowing
    the current sensor gap and original HY. Insufficient range rejects Start
    before writes; it does not silently shrink this headroom.
    """
    profile = plan_profile(channels, [target, target, None, None], "software",
                           mode=mode, address=address, previous_profile=previous_profile)
    channel = channels[0]
    _, step = _precision(channel)
    half_gap = abs(Decimal(str(channels[0]["pv"])) - Decimal(str(channels[1]["pv"]))) / 2
    margin = max(Decimal("3"), Decimal(str(profile["original_hysteresis"][0])) + half_gap + Decimal("0.5"))
    margin = (margin / step).to_integral_value(rounding=ROUND_CEILING) * step
    if margin > 15:
        raise ProfileError("Compressor sensor gap or HY needs excessive operating headroom; review the controller before standalone cooling")
    operating = float(Decimal(str(target)) - margin)
    _validate_number(channel, operating)
    current_sp = [float(c["sp"]) for c in channels]
    # Original HY is retained even if a prior interrupted run left a temporary
    # profile behind. Restoration remains the existing verified transaction.
    profile.update(hysteresis=list(profile["original_hysteresis"]),
                   operating_setpoints=[operating, current_sp[1], None, None],
                   retained_setpoints=[operating, *current_sp[1:]],
                   restore_setpoints=list(current_sp), accepted_restore_setpoints=list(current_sp),
                   headroom=dict(temperature=float(margin), humidity=None),
                   operation="cooling")
    profile["changed_hysteresis_channels"] = [i + 1 for i, c in enumerate(channels)
        if not _close(c["parameters"]["hy"], profile["hysteresis"][i])]
    return profile


def verify_profile(profile, channels):
    """Check all retained HY and selected physical SP after writes, before arm."""
    if device_identity(channels, profile["identity"]["mode"], profile["identity"]["address"]) != profile["identity"]:
        raise RuntimeError("Controller parameters outside SP/HY changed during profile verification")
    for index, channel in enumerate(channels):
        actual_hy = channel.get("parameters", {}).get("hy")
        if not finite(actual_hy) or not _close(actual_hy, profile["hysteresis"][index]):
            raise RuntimeError(f"CH{index + 1} HY profile readback mismatch")
        planned_sp = profile["operating_setpoints"][index]
        if planned_sp is not None and (not finite(channel.get("sp")) or not _close(channel["sp"], planned_sp)):
            raise RuntimeError(f"CH{index + 1} operating SP readback mismatch")
    verified = copy.deepcopy(profile)
    verified["status"] = "verified"
    return verified
