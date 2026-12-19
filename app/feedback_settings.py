"""Validated operator preferences for minimum OFF waits; never output commands."""
import math

DEFAULT_FEEDBACK_TIMING = dict(heating_steady_off_s=10., humidifying_off_s=5., drying_off_s=10.)
FEEDBACK_TIMING_RANGES = dict(heating_steady_off_s=(5., 60.), humidifying_off_s=(5., 120.),
                              drying_off_s=(10., 300.))


def validate_feedback_timing(values):
    if not isinstance(values, dict) or set(values) != set(DEFAULT_FEEDBACK_TIMING):
        raise ValueError("Provide heating, humidifying and drying minimum wait times")
    result = {}
    for name, (minimum, maximum) in FEEDBACK_TIMING_RANGES.items():
        value = values[name]
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            raise ValueError(f"{name} must be a number")
        try:
            number = float(value)
        except ValueError as exc:
            raise ValueError(f"{name} must be a number") from exc
        if not math.isfinite(number) or not minimum <= number <= maximum:
            raise ValueError(f"{name} must be between {minimum:g} and {maximum:g} seconds")
        result[name] = number
    return result
