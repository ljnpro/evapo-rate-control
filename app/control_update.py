"""Trusted, hash-pinned local feedback updates; never accesses hardware.

This is a restricted authoring interface, not a sandbox for untrusted code.
Only an explicit request in the experiment data directory is considered.
"""
from __future__ import annotations

import ast
import copy
import hashlib
import inspect
import math
from pathlib import Path
import re
import sys
import types


STATE_SCHEMA = 1
MAX_MODULE_BYTES = 512 * 1024


class ControlUpdateError(ValueError):
    pass


def allowed_roots(data_dir):
    data = Path(data_dir).resolve()
    roots = [data / "control_updates"]
    if data.name == "runs" and data.parent.name == "data":
        roots.append(data.parent.parent / "analysis" / "control-updates")
    workspace = Path.cwd().resolve()
    if (workspace / "app" / "server.py").is_file():
        roots.append(workspace / "analysis" / "control-updates")
    return [root.resolve() for root in roots]


def validate_request(request, data_dir):
    if not isinstance(request, dict) or request.get("schema") != 1 or type(request.get("schema")) is not int:
        raise ControlUpdateError("Control update schema must be 1")
    request_id = request.get("request_id")
    if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", request_id):
        raise ControlUpdateError("Control update needs a unique plain request_id")
    if request.get("state_schema") != STATE_SCHEMA or type(request.get("state_schema")) is not int:
        raise ControlUpdateError("Control state schema is incompatible")
    digest = request.get("sha256")
    if not isinstance(digest, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", digest):
        raise ControlUpdateError("Control update needs an exact SHA-256")
    version = request.get("algorithm_version")
    if not isinstance(version, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", version):
        raise ControlUpdateError("Control algorithm version is invalid")
    raw_path = request.get("module_path")
    if not isinstance(raw_path, str):
        raise ControlUpdateError("Control module_path must be an absolute local Python path")
    path = Path(raw_path)
    if not path.is_absolute():
        raise ControlUpdateError("Control module_path must be absolute")
    path = path.resolve(strict=True)
    if path.suffix.lower() != ".py" or not any(path.is_relative_to(root) for root in allowed_roots(data_dir)):
        raise ControlUpdateError("Control module is outside the allowed update directories")
    if path.stat().st_size > MAX_MODULE_BYTES:
        raise ControlUpdateError("Control module is too large")
    source = path.read_bytes()
    if hashlib.sha256(source).hexdigest() != digest.lower():
        raise ControlUpdateError("Control module SHA-256 does not match the request")
    return path, source


def load_candidate(request, data_dir):
    path, source = validate_request(request, data_dir)
    tree = ast.parse(source, filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(alias.name != "math" for alias in node.names):
                raise ControlUpdateError("Control modules may import only math and dataclasses")
        elif isinstance(node, ast.ImportFrom):
            allowed = (node.level == 0 and
                       ((node.module == "dataclasses" and all(a.name == "dataclass" for a in node.names))
                        or (node.module == "__future__" and all(a.name == "annotations" for a in node.names))))
            if not allowed:
                raise ControlUpdateError("Control modules may import only math and dataclasses")
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in {"open", "exec", "eval", "compile", "__import__", "input", "breakpoint"}:
                raise ControlUpdateError("Control modules must contain only pure feedback computation")
    module_name = "_control_update_" + request["request_id"].replace("-", "_") + "_" + request["sha256"][:12]
    module = types.ModuleType(module_name)
    module.__file__ = str(path)
    sys.modules[module_name] = module  # Required by dataclass type inspection.
    try:
        exec(compile(tree, str(path), "exec"), module.__dict__)
        if getattr(module, "ALGORITHM_VERSION", None) != request["algorithm_version"]:
            raise ControlUpdateError("Module algorithm version differs from the request")
        if (getattr(module, "CONTROL_STATE_SCHEMA", None) != STATE_SCHEMA
                or type(module.CONTROL_STATE_SCHEMA) is not int):
            raise ControlUpdateError("Module control state schema is incompatible")
        for name, methods in {
            "SoftwarePairController": ("step", "transition", "reset", "observe_idle", "change_feedback_sensor"),
            "ActuatorResponseModel": ("sample", "transition", "forecast", "pending_effect", "gate", "set_regime"),
        }.items():
            cls = getattr(module, name, None)
            if not inspect.isclass(cls) or any(not callable(getattr(cls, method, None)) for method in methods):
                raise ControlUpdateError(f"Control update lacks the required {name} interface")
        for kind in ("temperature", "humidity"):
            candidate = module.SoftwarePairController(kind)
            _validate_controller(candidate, module, kind)
            inspect.signature(candidate.step).bind(now=0., pv=25., target=25., active_direction=0,
                reported_output=0., mode="hold", identification_allowed=True, output_block_reason=None)
            inspect.signature(candidate.transition).bind(0, 0.)
            # Exercise only disposable pure defaults, never migrated live state.
            for stamp in (0., 1.):
                decision = candidate.step(now=stamp, pv=25., target=25., mode="hold")
                validate_decision(decision, module.ALGORITHM_VERSION)
            for direction in (-1, 1):
                active_probe = module.SoftwarePairController(kind)
                target = 25. + 5. * direction
                validate_decision(active_probe.step(now=0., pv=25., target=target, mode="hold"), module.ALGORITHM_VERSION)
                active_probe.transition(direction, 0.)
                validate_decision(active_probe.step(now=1., pv=25., target=target,
                    active_direction=direction, reported_output=100., mode="hold"), module.ALGORITHM_VERSION)
        return module
    except BaseException:
        sys.modules.pop(module_name, None)
        raise


def _validate_controller(controller, module, kind):
    if controller.kind != kind or not isinstance(controller.response_model, module.ActuatorResponseModel):
        raise ControlUpdateError("Control defaults have an incompatible state layout")
    tuning = controller.tuning
    for key in ("proportional", "integral", "prediction_s", "slope_tau_s", "overshoot_limit",
                "reverse_band", "far_band", "pulse_credit_s", "min_dwell_s"):
        value = getattr(tuning, key, None)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            raise ControlUpdateError(f"Control tuning {key} must be finite and nonnegative")
    if tuning.slope_tau_s <= 0 or tuning.min_dwell_s < 1:
        raise ControlUpdateError("Control tuning has an invalid time constant or off interval")


def validate_decision(decision, version):
    if (not isinstance(decision, dict) or type(decision.get("requested_direction")) is not int
            or decision["requested_direction"] not in (-1, 0, 1)
            or type(decision.get("force_stop")) is not bool or decision.get("algorithm") != version):
        raise ControlUpdateError("Control step returned an incompatible decision")
    for key in ("demand", "duty", "predicted_pv", "rate_per_s", "integral", "min_dwell_s"):
        value = decision.get(key)
        if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value):
            raise ControlUpdateError(f"Control decision {key} must be finite")
    if not -1. <= decision["demand"] <= 1. or not 0. <= decision["duty"] <= 1. or decision["min_dwell_s"] < 0:
        raise ControlUpdateError("Control decision contains an out-of-range demand or timer")


def validate_staged_controllers(supervisor, replacements, channels, now, version):
    """Try the actual migrated feedback state on a second disposable copy.

    No transition is committed, no supervisor/pair state is edited and no
    controller API is available here. Cached readback is sufficient to check
    interface/state compatibility; this does not certify future behavior.
    """
    current_pairs = {id(pair) for pair in supervisor.pairs}
    readings = copy.deepcopy(channels)
    for pair, _, replacement in replacements:
        if id(pair) not in current_pairs:
            continue
        probe = copy.deepcopy(replacement)
        stamp = max(float(now), probe.last_time if probe.last_time is not None else float(now))
        direction = -1 if pair.active_channel == pair.high_channel else 1 if pair.active_channel == pair.low_channel else 0
        feedback = pair.mean_pv
        if supervisor.control_engine == "classic":
            channel_id = pair.feedback_channel or pair.active_channel or pair.low_channel
            feedback = readings[channel_id - 1].get("pv")
        if pair.target is None:
            probe.observe_idle(stamp, feedback, supervisor._identification_allowed(pair))
            continue
        output = readings[pair.active_channel - 1].get("output", 0.) if pair.active_channel else 0.
        if pair.name == "humidity" and callable(getattr(probe.response_model, "observe_environment", None)):
            probe.response_model.observe_environment(stamp, supervisor.pairs[0].mean_pv)
        decision = probe.step(now=stamp, pv=feedback, target=pair.target,
            active_direction=direction, reported_output=output, mode=supervisor.control_mode,
            identification_allowed=supervisor._identification_allowed(pair), output_block_reason=None)
        validate_decision(decision, version)


def migrate_controller(old, module):
    """Fresh defaults plus detached old state; preserve in-flight dose and dwell."""
    kind = old.kind
    new = module.SoftwarePairController(kind)
    previous_module = sys.modules.get(type(old).__module__)
    previous_default = getattr(previous_module, "TUNING", {}).get(kind)
    custom_tuning = previous_default is None or vars(old.tuning) != vars(previous_default)
    tuning = (module.ControlTuning(**copy.deepcopy(vars(old.tuning))) if custom_tuning
              else module.TUNING[kind])
    state = {key: copy.deepcopy(value) for key, value in vars(old).items()
             if key not in ("response_model", "tuning")}
    response = module.ActuatorResponseModel(kind)
    response.__dict__.update(copy.deepcopy(vars(old.response_model)))
    new.__dict__.update(state)
    new.tuning, new.response_model = tuning, response
    _validate_controller(new, module, kind)
    if new.diagnostics:
        new.diagnostics["algorithm"] = module.ALGORITHM_VERSION
    return new


def stage_controllers(supervisor, module):
    pairs = {}
    for device_pairs in supervisor._device_states.values():
        for pair in device_pairs:
            pairs[id(pair)] = pair
    for pair in supervisor.pairs:
        pairs[id(pair)] = pair
    return [(pair, pair.control, migrate_controller(pair.control, module))
            for pair in pairs.values() if pair.control is not None]
