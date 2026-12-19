"""Local KCM-XJ4 dashboard. No serial device is opened at startup."""
from __future__ import annotations
from target_transition import TargetTransition, air_state

import argparse
import copy
import csv
import hashlib
import io
import json
import logging
import math
import os
from pathlib import Path
import re
import signal
import shutil
import sys
import threading
import tempfile
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "vendor"))
from protocol import SerialController, SerialTransactionError, SerialResponseTimeout
from discovery import discover_controller, usb_ports
from interlock import InterlockSupervisor, InterlockInterrupted
import interlock as interlock_module
from control_update import ControlUpdateError, load_candidate, stage_controllers, validate_staged_controllers,migrate_controller
from native_context import NativeContextAuthority
from native_refresh import IdleProfileRefresh
from native_ledger import NativeLedger
from native_startup import NativeStartupHistory
from native_qualification import NativeQualificationProvider
from native_source_update import stage_all_sources,validate_all_sources,commit_all_sources,unique_pairs
from control_commands import TargetCommandInbox, plain_command_id
from feedback_settings import DEFAULT_FEEDBACK_TIMING, validate_feedback_timing
from control_handover import load_observations
from timebase import DISPLAY_TIME_ZONE, eastern_iso, eastern_now
from control_profile import ProfileError, device_identity, plan_profile, plan_cooling_profile, verify_profile, restoration_is_verified
from control import ALGORITHM_VERSION
from mist_host import MistHost, OneReadback

NAMES = ["Cooling", "Heating", "Dehumidifying", "Humidifying"]
CSV_FIELDS = ["timestamp", "elapsed_s", "mode", "valid"] + [f"{key}{i}" for key in ("pv", "sp", "output", "disabled") for i in range(1, 5)] + ["temperature_phase", "humidity_phase", "temperature_buffer_s", "humidity_buffer_s", "temperature_enabled", "humidity_enabled"]
CSV_FIELDS += [f"{pair}_{field}" for field in ("mean", "difference", "difference_warning") for pair in ("temperature", "humidity")]
CSV_FIELDS += ["control_mode", "target_revision", "temperature_target", "humidity_target", "temperature_reached", "humidity_reached"]
CSV_FIELDS += ["timestamp_eastern", "time_zone", "control_engine", "control_algorithm", "sample_interval_s"]
CSV_FIELDS += ["operation", "compressor_restart_remaining_s"]
CSV_FIELDS += [f"{key}{i}" for key in ("commanded_on", "reported_on", "hy") for i in range(1, 5)]
CSV_FIELDS += [f"sensor_valid{i}" for i in range(1, 5)] + ["temperature_valid", "humidity_valid"]
CONTROL_DIAGNOSTICS = ("duty", "rate_per_s", "predicted_pv", "filtered_pv", "integral",
                       "decision", "on_dwell_s", "off_dwell_s", "gain_prior", "gain_estimate",
                       "response_status", "response_samples",
                       "feedback_basis", "feedback_channel", "feedback_pv", "feedback_conflict",
                       "feedback_selection_reason", "output_block_reason", "authority_limited",
                       "authority_margin", "local_output_pv", "local_operating_sp", "local_hysteresis",
                       "identification_allowed", "temperature_trend_per_s", "temperature_trend_span_s",
                       "identification_gate_reason", "response_gain", "response_delay_s", "response_tau_s",
                       "passive_drift_per_s", "pending_response",
                       "drying_feedback_observed", "dry_available_on_s", "dry_available_duty",
                       "dry_authority_observed", "dry_pump_rest_remaining_s",
                       "feedback_integral_learning", "dry_load_following", "dry_load_integral_floor",
                       "dry_load_progress_refills", "dry_load_on_remaining_s",
                       "dry_load_budget_exhausted", "dry_load_total_powered_s")
CSV_FIELDS += [f"{pair}_{field}" for pair in ("temperature", "humidity") for field in CONTROL_DIAGNOSTICS]
CSV_TEXT_FIELDS = {"timestamp", "timestamp_eastern", "time_zone", "mode", "control_mode", "control_engine", "control_algorithm"}
CSV_FIELDS += ["requested_temperature_target", "requested_humidity_target", "target_transition_id", "target_transition_phase"]
CSV_TEXT_FIELDS.add("operation")
CSV_TEXT_FIELDS.update(("target_transition_id", "target_transition_phase"))
CSV_TEXT_FIELDS.update(f"{pair}_feedback_basis" for pair in ("temperature", "humidity"))
CSV_TEXT_FIELDS.update(f"{pair}_response_status" for pair in ("temperature", "humidity"))
CSV_NULLABLE_DIAGNOSTIC_TEXT_FIELDS = {
    f"{pair}_{field}" for pair in ("temperature", "humidity")
    for field in ("feedback_selection_reason", "output_block_reason", "identification_gate_reason")
}
CSV_TEXT_FIELDS.update(CSV_NULLABLE_DIAGNOSTIC_TEXT_FIELDS)
METADATA_IO_LOCK = threading.RLock()
MAX_BUFFERED_SAMPLES = 3600


class UncertainCSVWrite(OSError):
    def __init__(self, message, safe_prefix_bytes):
        super().__init__(message)
        self.safe_prefix_bytes = safe_prefix_bytes


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def dump_json(path, obj):
    # Windows readers without FILE_SHARE_DELETE can briefly prevent replace.
    # Serialize our own readers/writers and tolerate bounded external locks.
    temp = None
    with METADATA_IO_LOCK:
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                             prefix="." + path.name + ".", suffix=".tmp", delete=False) as f:
                temp = Path(f.name)
                json.dump(obj, f, ensure_ascii=False, indent=2, allow_nan=False)
                f.flush()
                os.fsync(f.fileno())
            for attempt in range(5):
                try:
                    os.replace(temp, path)
                    break
                except OSError as exc:
                    if attempt == 4 or not (isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32, 33)):
                        raise
                    time.sleep(.01 * 2 ** attempt)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)


def read_json(path):
    with METADATA_IO_LOCK:
        return json.loads(path.read_text(encoding="utf-8"))


class SimulationController:
    def __init__(self):
        self.sp = [40., 15., 40., 20.]
        self.pv = [21.5, 21.2, 32.4, 33.6]
        self.environment = [21.35, 33.0]
        self.disabled = [True] * 4
        self.hy = [3.] * 4
        self.last = time.monotonic()

    def connect(self):
        return self.read_snapshot()

    def close(self):
        pass

    def read_parameters(self):
        # Demonstration only: CH1 screenshot values, not a hardware configuration.
        return [dict(config_privilege=18, cycle_time=10, alp=0, sp=self.sp[i], al=300., sc=0., p=0., i=240, d=30, at=0, hy=self.hy[i], cool=1 if i in (0, 2) else 0, dp=1, psh=999.9, psl=0.) for i in range(4)]

    def read_snapshot(self):
        t = time.monotonic()
        dt = min(t - self.last, 2.)
        self.last = t
        params = self.read_parameters()
        result = []
        # Two colocated sensor pairs share one physical quantity per pair.
        # This is an illustrative environment, not a controller tuning model.
        offsets = [.15, -.15, -.6, .6]
        for pair in range(2):
            down, up = pair * 2, pair * 2 + 1
            value = self.environment[pair]
            downward = max(0., value + offsets[down] - self.sp[down]) if not self.disabled[down] else 0.
            upward = max(0., self.sp[up] - value - offsets[up]) if not self.disabled[up] else 0.
            ambient = 22. if pair == 0 else 35.
            self.environment[pair] += (upward - downward) * dt / 40. + (ambient-value) * dt / 600.
        for i in range(4):
            self.pv[i] = self.environment[i // 2] + offsets[i]
            value = round(self.pv[i] + .03 * math.sin(t / 3 + i), 1)
            error = value - self.sp[i] if i in (0, 2) else self.sp[i] - value
            result.append(dict(id=i+1, pv=value, sp=self.sp[i], output=0 if self.disabled[i] else round(max(0, min(100, error * 20))), output_disabled=self.disabled[i], alarm_disabled=False, alarm=0, decimals=1, parameters=params[i]))
        return result

    def set_setpoint(self, channel, value):
        if channel not in range(1, 5) or not math.isfinite(value):
            raise ValueError("Invalid channel or target")
        self.sp[channel-1] = round(value, 1)

    def set_output_disabled(self, channel, disabled):
        self.disabled[channel-1] = bool(disabled)

    def set_hysteresis(self, channel, value):
        if isinstance(channel, bool) or not isinstance(channel, int) or channel not in range(1, 5) or isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError("Invalid channel or hysteresis")
        offset = (channel - 1) // 2 * 2
        if not all(self.disabled[offset:offset + 2]):
            raise ValueError("Both pair outputs must be disabled before changing HY")
        if not .1 <= value <= 100 or abs(round(value, 1) - value) > 1e-8:
            raise ValueError("Unsupported hysteresis")
        self.hy[channel - 1] = float(value)
        return self.read_parameters()


class Dashboard:
    def __init__(self, data_dir, factory=SerialController, *, recovery_dir=None, handover_run=None):
        self.data_dir = Path(data_dir)
        self.recovery_dir = Path(recovery_dir) if recovery_dir is not None else self.data_dir / ".recovery"
        self._run_locations = {}
        self._recovery_error = None
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            self.recovery_dir.mkdir(parents=True, exist_ok=True)
        self.factory = factory
        self._handover_run = handover_run
        self._handover_consumed = False
        self.lock = threading.RLock()
        self.operations = threading.RLock()
        self.write_gate = threading.RLock()
        self.stop_gate = threading.Lock()
        self.log_lock = threading.RLock()
        self.emergency = threading.Event()
        self._target_transition = TargetTransition()
        self._native_context = NativeContextAuthority()
        self._native_ledger = NativeLedger()
        self._native_engines = {}
        self._native_engine_archive = []
        self._native_startup = NativeStartupHistory(self)
        self._native_qualification = NativeQualificationProvider(self)
        self._native_refresh = IdleProfileRefresh()
        self._native_observed_at = float('-inf')
        self.normal_quit_handler = None
        self.supervisor = InterlockSupervisor(should_stop=self.emergency.is_set)
        self.supervisor.native_context_provider = self._native_context_snapshot
        self.supervisor.native_permission_observer = self._native_permission_issued
        self.supervisor.native_managed_pair_tick = self._native_managed_pair_tick
        self._mist = MistHost(self)
        self.supervisor.mist_hooks = self._mist
        active_module = sys.modules.get(interlock_module.SoftwarePairController.__module__)
        self.active_control_algorithm = getattr(active_module, "ALGORITHM_VERSION", ALGORITHM_VERSION)
        self.active_control_sha256 = None
        self._control_update_seen = set()
        self._control_update_signature = None
        self.control_update_result = None
        self.feedback_timing = dict(DEFAULT_FEEDBACK_TIMING)
        self.feedback_timing_revision = 0
        self.feedback_timing_warning = None
        try:
            saved_timing = read_json(self.data_dir / "feedback-timing.json")
            self.feedback_timing = validate_feedback_timing(saved_timing["values"])
            revision = saved_timing.get("revision", 0)
            if type(revision) is not int or revision < 0:
                raise ValueError("Invalid saved feedback timing revision")
            self.feedback_timing_revision = revision
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError) as exc:
            self.feedback_timing = dict(DEFAULT_FEEDBACK_TIMING)
            self.feedback_timing_warning = f"Saved minimum waits could not be loaded: {exc}"
        self.target_commands = TargetCommandInbox(self.data_dir, write_json=dump_json)
        try:
            previous_update = read_json(self.data_dir / "control-update-result.json")
            if isinstance(previous_update, dict) and isinstance(previous_update.get("request_id"), str):
                self._control_update_seen.add(previous_update["request_id"])
        except (OSError, ValueError, TypeError):
            pass
        self.pending_stops = 0
        self._stopping = 0
        self._preparing_run = None
        self.profile_restore_warning = None
        self._profile_warning_scope = None
        self.stop_requested_reason = None
        self.stop_intent_revision = 0
        self.done = threading.Event()
        self.controller = SimulationController()
        self.mode = "simulation"
        self.connected = True
        self.port, self.baudrate, self.address = "COM3", 9600, 1
        self.port_selection = "manual"
        self.connection_lost = False
        self.channels = []
        self.events = []
        self.samples = []
        self.recording = False
        self.control_owned = False
        self.idle_safe_monitor = False
        self._off_retry_at = float("-inf")
        self.readback_verified = False
        self.run = None
        self.started_mono = None
        self.bindings = dict(temperature=True, humidity=True)
        self.error = None
        self.storage_warning = None
        self._storage_issues = {}
        self._pending_samples = []
        self._csv_repair_offsets = {}
        self._metadata_dirty = False
        self._export_pending = False
        self._lost_samples = 0
        self.stop_results = []
        self.stop_confirmed = False
        self.cooldown_records = self._load_cooldowns()
        self._restored_device_keys = set()
        self._bind_interlock_device()
        self._discover_recovery_runs()
        self._recover_runs()
        self._accept(self.controller.read_snapshot())
        self.event("info", "Preview ready. No serial port is open.")

    def _invalidate_native_context(self, reason, *, end_session=False):
        self._native_context.invalidate(reason, end_session=end_session)
        if end_session or 'uncertainty' in reason or 'failed' in reason:
            self._native_ledger.mark_uncertain()
        for pair in self.supervisor.pairs:
            if pair.control is not None:
                pair.control.native_context_attestation = None

    def _native_context_snapshot(self, channels, observed_at):
        return self._native_context.snapshot(channels, observed_at,
            target_revision=(self.run or {}).get("target_revision", 0),
            observed_at=getattr(self.controller, 'last_snapshot_received_at', observed_at),
            stopped=self.emergency.is_set() or bool(self.pending_stops or self._stopping))

    def request_native_context_refresh(self, request):
        """Data-only request; the normal owner performs I/O at an idle point."""
        return self._native_refresh.request(request)

    def _native_managed_pair_tick(self,controller,pair,channels,stamp,wall):
        owner=self._native_engines.get(id(pair))
        return owner.tick(controller,pair,channels,stamp,wall) if owner is not None else None

    def attach_native_runtime(self,pair,facade,backup,ceilings,*,policy=None,backup_qualified=False):
        """Explicit native installation at known all-OFF, not an engine callback."""
        from native_pair_runtime import NativePairRuntime
        with self.operations,self.write_gate,self.lock:
            if (self.emergency.is_set() or self.pending_stops or self._stopping or self._mist.active
                    or not self.readback_verified or not self._native_ledger.initialized
                    or self.mode!='serial' or time.monotonic()-self._native_observed_at>3.
                    or any(c.get('output_disabled') is not True for c in self.channels)
                    or pair not in self.supervisor.pairs or id(pair) in self._native_engines):
                raise ControlUpdateError('Managed installation needs known OFF and native history bound')
            owner=NativePairRuntime(self,pair,facade,backup,ceilings,policy=policy,backup_qualified=backup_qualified)
            owner.gate.source_sha256=facade.source_sha256.lower()
            pair.control=facade;self._native_engines[id(pair)]=owner
            return owner

    def install_native_runtimes(self,module,source_sha256,*,backup_factory,ceiling_factory,
                                policy=None,backup_qualified=False):
        """Native-owned explicit cold/safe-point install; never auto-clear Stop.

        Caller must independently adopt an actual prior-water bound first.
        Empty/missing independent ceiling or backup qualification stays closed.
        All pairs are staged before any pair object is replaced.
        """
        from control_bridge import D27BPrimaryFacade
        from native_pair_runtime import NativePairRuntime
        with self.operations,self.write_gate,self.lock:
            if (not isinstance(source_sha256,str) or len(source_sha256)!=64
                    or any(c not in '0123456789abcdefABCDEF' for c in source_sha256)):
                raise ControlUpdateError('Native source needs an exact compiled/loaded SHA-256 binding')
            if (self.emergency.is_set() or self.pending_stops or self._stopping or self._mist.active
                    or not self.supervisor.armed or self._native_ledger.outputs_uncertain or not self._native_ledger.initialized
                    or self.mode!='serial' or time.monotonic()-self._native_observed_at>3.
                    or self._native_engines or self.supervisor.control_engine!='software'
                    or self.supervisor.operation!='experiment'
                    or any(c.get('output_disabled') is not True for c in self.channels)):
                raise ControlUpdateError('Native runtime install requires owned known-OFF software experiment')
            staged=[]
            for pair in self.supervisor.pairs:
                holder={}
                cfg=dict(mist_host_quantum_s=self._mist.quantum_s,mist_host_startup_grace_s=15.,
                    mist_host_timed_capability=dict(self._mist.TIMED_CAPABILITY)) if pair.name=='humidity' else {}
                cfg.update(self.feedback_timing)
                initial=pair.control
                if (getattr(initial,'native_managed_facade',False)
                        or getattr(initial,'last_time',None) is not None or getattr(initial,'diagnostics',None)):
                    raise ControlUpdateError('Native initial adoption requires a never-evaluated prepared brain')
                facade=D27BPrimaryFacade(pair.name,module,source_sha256,
                    facts_provider=lambda h=holder:h['owner'].facts() if 'owner' in h else None,
                    request_provider=lambda h=holder:h['owner'].actual_requests() if 'owner' in h else (),
                    configuration=cfg,migration_provider=migrate_controller,initial_controller=initial)
                owner=NativePairRuntime(self,pair,facade,backup_factory(pair.name),ceiling_factory(pair.name),
                    policy=policy,backup_qualified=backup_qualified)
                holder['owner']=owner;owner.gate.source_sha256=source_sha256.lower()
                staged.append((pair,pair.control,owner))
            if self.emergency.is_set() or any(pair.control is not old for pair,old,_ in staged):
                raise ControlUpdateError('Native installation superseded before commit')
            for pair,_,owner in staged:
                pair.control=owner.facade;self._native_engines[id(pair)]=owner
            return tuple(owner for _,_,owner in staged)

    def _prepare_native_lifecycle(self, control_engine, operation):
        """Detach old-session/other-engine ports; physical ledger is untouched.

        No old managed object is adopted as a new initial source. Same-session
        Software Stop/Start keeps the runtime and its quarantine/cost state.
        """
        module=sys.modules.get(interlock_module.SoftwarePairController.__module__)
        for pair in unique_pairs(self.supervisor):
            owner=self._native_engines.get(id(pair))
            if owner is None:continue
            if (control_engine=='software' and operation=='experiment'
                    and owner.installed_session_id==self._native_ledger.session_id):continue
            self._native_engine_archive.append(owner)
            del self._native_engines[id(pair)]
            # A different serial session has no private-model continuity.
            clean=(owner.facade.source_controller if owner.installed_session_id==self._native_ledger.session_id else None)
            pair.control=clean if clean is not None else module.SoftwarePairController(pair.name)

    def _activate_native_start(self, metadata, control_engine, operation):
        """Default packaged activation, only after native profile/arm/OFF proof."""
        if self.mode!='serial' or control_engine!='software' or operation!='experiment':return
        from backup_control import BackupController,FeedbackConfig
        from native_limits import NativeCeilingRegistry
        from native_bundle import BUNDLED_PRIMARY_SHA256
        self._native_startup.begin_run(metadata['id'],time.monotonic())
        if not self._native_engines:
            module=sys.modules.get(interlock_module.SoftwarePairController.__module__)
            digest=self.active_control_sha256 or BUNDLED_PRIMARY_SHA256
            self.install_native_runtimes(module,digest,
                backup_factory=lambda name:BackupController(FeedbackConfig(.15 if name=='temperature' else 2.,
                    1.5 if name=='temperature' else 8.)),
                ceiling_factory=lambda name:self._native_qualified_registry(NativeCeilingRegistry),
                backup_qualified=False)
        elif any(o.installed_session_id!=self._native_ledger.session_id for o in self._native_engines.values()):
            raise ControlUpdateError('Old-session managed runtime cannot resume')
        metadata['native_bootstrap']=self._native_startup.metadata(time.monotonic())
        metadata['native_runtime']=dict(primary_source_sha256=self.active_control_sha256 or BUNDLED_PRIMARY_SHA256,
            independent_backup_qualified=False,activation='owned-all-OFF verified native profile')
        self._native_qualification.poll()

    def _native_qualified_registry(self,registry_type):
        registry=registry_type(self._native_ledger,authority=self._native_context,
            quantum_s=self._mist.quantum_s,timed_max_s=self._mist.TIMED_CAPABILITY['max_s'])
        self._native_qualification.attach(registry)
        return registry

    def _native_observe_output(self, channels, observed_at):
        run = self.run or {}
        self._native_ledger.set_intent(target_revision=run.get('target_revision',0),
            stop_revision=self.stop_intent_revision,stopped=self.emergency.is_set())
        frame=self._native_ledger.observe(channels,observed_at)
        self._native_qualification.note_frame(frame)
        return frame

    def _native_permission_issued(self, channel, issued_at):
        # Existing interlock authority still decides legacy actuation. This
        # independent audit owns its issued/actual history, never the brain.
        for owner in self._native_engines.values():
            issued=getattr(owner,'dispatch_issue',None)
            if issued is not None and issued.channel==channel:
                self._native_ledger.claim_dispatch(issued)
                return
        if self._native_ledger.dispatched_open_issue(channel) is not None:return
        dose=self._mist.deadline.dose if channel==4 else None
        nominal=dose['duration_s'] if dose is not None else None
        source='existing-interlock:'+(self.active_control_sha256 or 'packaged-source-unattested')
        issue=self._native_ledger.issue(channel,issued_at,source=source,
            nominal_s=nominal,exposure_upper_s=None,mode=dose['mode'] if dose is not None else 'NORMAL')
        self._native_ledger.claim_dispatch(issue)

    def _device_key(self):
        return (self.mode, self.port.upper(), self.address)

    def _run_directory(self, run_id):
        return self._run_locations.get(run_id, self.data_dir / run_id)

    def _metadata_paths(self):
        paths = {path.parent.name: path for path in self.data_dir.glob("*/run.json")}
        with self.lock:
            locations = list(self._run_locations.items())
        paths.update({key: directory / "run.json" for key, directory in locations})
        return list(paths.values())

    @staticmethod
    def _prefix_digest(path, length=None):
        digest, size = hashlib.sha256(), 0
        with path.open("rb") as stream:
            while length is None or size < length:
                chunk = stream.read(1024 * 1024 if length is None else min(1024 * 1024, length - size))
                if not chunk:
                    break
                digest.update(chunk)
                size += len(chunk)
        if length is not None and size != length:
            raise OSError("Recovery CSV is incomplete")
        return digest.hexdigest(), size

    def _verify_recovery(self, directory):
        marker = read_json(directory / "recovery.json")
        if (marker.get("run_id") != directory.name or
                marker.get("primary_data_dir") != str(self.data_dir.resolve())):
            raise OSError("Recovery origin does not match this recording store")
        digest, _ = self._prefix_digest(directory / "samples.csv", int(marker["csv_prefix_bytes"]))
        if digest != marker["csv_prefix_sha256"]:
            raise OSError("Recovery CSV history verification failed")
        if "output_edge_prefix_bytes" in marker:
            digest, _ = self._prefix_digest(directory / "output-edges.jsonl", marker["output_edge_prefix_bytes"])
            if digest != marker["output_edge_prefix_sha256"]:
                raise OSError("Recovery output-edge history verification failed")
        metadata = read_json(directory / "run.json")
        if metadata.get("id") != directory.name or not metadata.get("storage_using_backup"):
            raise OSError("Recovery metadata is incomplete")
        return metadata

    def _discover_recovery_runs(self):
        for marker in self.recovery_dir.glob("*/recovery.json"):
            directory = marker.parent
            if not re.fullmatch(r"[0-9]{8}-[0-9]{6}-[a-f0-9]{6}", directory.name):
                continue
            try:
                self._verify_recovery(directory)
                with self.lock:
                    self._run_locations[directory.name] = directory
            except (OSError, ValueError, KeyError, TypeError):
                continue

    def _storage_fields(self, run_id, metadata, *, backup=None):
        directory = self._run_directory(run_id)
        metadata.update(storage_primary_path=str((self.data_dir / run_id).resolve()),
                        storage_location=str(directory.resolve()),
                        storage_using_backup=bool(directory != self.data_dir / run_id) if backup is None else backup)
        if self.run is not None and self.run["id"] == run_id:
            metadata.update(storage_buffered_samples=len(self._pending_samples), storage_lost_samples=self._lost_samples)
        return metadata

    def _activate_recovery(self, run_id, metadata, *, new_run=False, csv_prefix_bytes=None):
        """Copy and verify complete history, atomically publish, then switch.

        The source remains untouched. A marker in the committed directory makes
        recovery discoverable even when the original store cannot be written.
        Staging directories are never considered sessions after a restart.
        """
        source = self._run_directory(run_id)
        if source != self.data_dir / run_id:
            return False
        if csv_prefix_bytes is None:
            csv_prefix_bytes = self._csv_repair_offsets.get(run_id)
        stage = None
        try:
            self.recovery_dir.mkdir(parents=True, exist_ok=True)
            final = self.recovery_dir / run_id
            if final.exists():
                self._verify_recovery(final)
                marker = read_json(final / "recovery.json")
            else:
                stage = self.recovery_dir / ("." + run_id + "." + uuid.uuid4().hex + ".pending")
                stage.mkdir()
                target_csv = stage / "samples.csv"
                if new_run:
                    with target_csv.open("w", encoding="utf-8-sig", newline="") as stream:
                        csv.DictWriter(stream, CSV_FIELDS).writeheader()
                        stream.flush()
                        os.fsync(stream.fileno())
                else:
                    with (source / "samples.csv").open("rb") as original, target_csv.open("wb") as copied:
                        if csv_prefix_bytes is None:
                            shutil.copyfileobj(original, copied, length=1024 * 1024)
                        else:
                            remaining = csv_prefix_bytes
                            while remaining:
                                chunk = original.read(min(1024 * 1024, remaining))
                                if not chunk:
                                    raise OSError("The durable CSV history is incomplete")
                                copied.write(chunk)
                                remaining -= len(chunk)
                        copied.flush()
                        os.fsync(copied.fileno())
                    if self._prefix_digest(source / "samples.csv", csv_prefix_bytes) != self._prefix_digest(target_csv):
                        raise OSError("Recovery copy did not preserve CSV history")
                buffered = [item for key, item in self._pending_samples if key == run_id]
                if buffered:
                    self._append_sample_batch(target_csv, buffered)
                digest, size = self._prefix_digest(target_csv)
                copied_meta = dict(metadata, storage_primary_path=str((self.data_dir / run_id).resolve()),
                                   storage_location=str(final.resolve()), storage_using_backup=True,
                                   storage_buffered_samples=0)
                dump_json(stage / "run.json", copied_meta)
                marker = dict(run_id=run_id, primary_data_dir=str(self.data_dir.resolve()),
                              csv_prefix_bytes=size, csv_prefix_sha256=digest, committed_at=now(),
                              buffered_count=len(buffered), buffered_sha256=self._rows_digest(buffered))
                edge_source = source / "output-edges.jsonl"
                if edge_source.exists():
                    edge_prefix=self._mist.repair_offsets.get(str(edge_source))
                    with edge_source.open("rb") as edge_original, (stage / "output-edges.jsonl").open("wb") as edge_copy:
                        if edge_prefix is None:shutil.copyfileobj(edge_original,edge_copy)
                        else:
                            remaining=edge_prefix
                            while remaining:
                                chunk=edge_original.read(min(remaining,1024*1024))
                                if not chunk:raise OSError("Durable output-edge prefix is incomplete")
                                edge_copy.write(chunk);remaining-=len(chunk)
                        edge_copy.flush(); os.fsync(edge_copy.fileno())
                    edge_digest, edge_size = self._prefix_digest(stage / "output-edges.jsonl")
                    if (edge_digest, edge_size) != self._prefix_digest(edge_source,edge_prefix):
                        raise OSError("Recovery copy did not preserve output-edge history")
                    marker.update(output_edge_prefix_bytes=edge_size, output_edge_prefix_sha256=edge_digest)
                dump_json(stage / "recovery.json", marker)
                os.replace(stage, final)
                stage = None
                self._verify_recovery(final)
            count = int(marker.get("buffered_count", 0))
            pending = [item for key, item in self._pending_samples if key == run_id]
            if count and pending:
                if len(pending) < count or self._rows_digest(pending[:count]) != marker.get("buffered_sha256"):
                    raise OSError("Recovery rows do not match the pending recording queue")
                remaining = count
                retained = []
                for key, item in self._pending_samples:
                    if key == run_id and remaining:
                        remaining -= 1
                    else:
                        retained.append((key, item))
                self._pending_samples = retained
            with self.lock:
                self._run_locations[run_id] = final
            self._csv_repair_offsets.pop(run_id, None)
            self._storage_fields(run_id, metadata, backup=True)
            with self.lock:
                if self.run is not None and self.run["id"] == run_id:
                    self._storage_fields(run_id, self.run, backup=True)
            self._recovery_error = None
            self.event("warning", f"Recording switched to backup: {final}")
            return True
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self._recovery_error = str(exc)
            return False
        finally:
            if stage is not None and stage.resolve().is_relative_to(self.recovery_dir.resolve()):
                shutil.rmtree(stage, ignore_errors=True)

    @staticmethod
    def _rows_digest(rows):
        return hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()

    def _write_run_json(self, run_id, filename, metadata):
        with self.log_lock:
            return self._write_run_json_locked(run_id, filename, metadata)

    def _write_run_json_locked(self, run_id, filename, metadata):
        if filename == "run.json":
            self._storage_fields(run_id, metadata)
        try:
            dump_json(self._run_directory(run_id) / filename, metadata)
        except OSError:
            with self.lock:
                basis = copy.deepcopy(self.run.copy()) if self.run is not None and self.run["id"] == run_id else copy.deepcopy(metadata)
            if not self._activate_recovery(run_id, basis):
                raise
            if filename == "run.json":
                self._storage_fields(run_id, metadata)
            elif filename == "export.json" and isinstance(metadata.get("metadata"), dict):
                self._storage_fields(run_id, metadata["metadata"])
            dump_json(self._run_directory(run_id) / filename, metadata)

    def _initialize_run_storage(self, run_id, metadata):
        directory = self.data_dir / run_id
        self._storage_fields(run_id, metadata)
        try:
            directory.mkdir()
            dump_json(directory / "run.json", metadata)
            with (directory / "samples.csv").open("w", encoding="utf-8-sig", newline="") as stream:
                csv.DictWriter(stream, CSV_FIELDS).writeheader()
                stream.flush()
                os.fsync(stream.fileno())
        except OSError:
            if not self._activate_recovery(run_id, metadata, new_run=True):
                raise
        return self._run_directory(run_id)

    def _load_cooldowns(self):
        try:
            records = read_json(self.data_dir / "cooldowns.json")
            return records if isinstance(records, dict) else {}
        except (OSError, ValueError):
            return {}

    def _bind_interlock_device(self):
        key = self._device_key()
        self.supervisor.bind_device(key)
        if key in self._restored_device_keys:
            return
        self._restored_device_keys.add(key)
        record = self.cooldown_records.get(":".join(map(str, key)), {})
        if not isinstance(record, dict):
            return
        remaining = {}
        for pair in ("temperature", "humidity"):
            deadline = record.get(pair)
            if isinstance(deadline, (int, float)) and not isinstance(deadline, bool) and math.isfinite(deadline):
                remaining[pair] = min(self.supervisor.deadtime_s, max(0., deadline - time.time()))
        self.supervisor.restore_cooldowns(remaining, time.monotonic())
        deadline = record.get("compressor")
        if isinstance(deadline, (int, float)) and not isinstance(deadline, bool) and math.isfinite(deadline):
            self.supervisor.restore_compressor_cooldown(max(0., deadline - time.time()))

    def _save_cooldowns(self):
        # Only called after confirmed hardware shutdown. Never delay the actual
        # output-disable commands with persistence; reopening retains remaining
        # off time after a real run, without adding a cold-start wait.
        remaining = self.supervisor.cooldowns(time.monotonic())
        key = ":".join(map(str, self._device_key()))
        stamp = time.time()
        self.cooldown_records[key] = {pair: stamp + seconds for pair, seconds in remaining.items()}
        self.cooldown_records[key]["compressor"] = stamp + self.supervisor.compressor_state()["remaining_s"]
        try:
            dump_json(self.data_dir / "cooldowns.json", self.cooldown_records)
        except OSError:
            logging.exception("Unable to persist controller off intervals")

    def _recover_runs(self):
        for path in self._metadata_paths():
            try:
                meta = read_json(path)
                if meta.get("status") == "recording":
                    meta.update(status="interrupted", ended_at=now(), note="Service interrupted. No automatic reconnection or output restart; hardware state unknown.")
                    dump_json(path, meta)
            except (OSError, ValueError):
                continue

    def event(self, level, message):
        item = dict(timestamp=now(), level=level, message=message)
        item.update(timestamp_eastern=eastern_iso(item["timestamp"]), time_zone=DISPLAY_TIME_ZONE)
        with self.lock:
            self.events.append(item)
            self.events = self.events[-150:]
        if hasattr(self,"_mist") and self._mist.active:
            if len(self._mist.deferred_audit)<1024:self._mist.deferred_audit.append(item)
            else:
                # Explicit visible accounting, never block an urgent OFF for logging.
                self._storage_issues["audit"]="Deferred audit buffer full; UI events remain available; output edges are retained separately"
                self.storage_warning=" ".join(self._storage_issues.values())
            return
        try:
            with (self.data_dir / "audit.jsonl").open("a", encoding="utf-8") as f:
                f.write(json.dumps(item, ensure_ascii=False) + "\n")
        except OSError:
            # Disk failure must never prevent device stop attempts.
            pass

    def _accept(self, channels, *, observed_at=None):
        self._native_observed_at = (getattr(self.controller, 'last_snapshot_received_at', time.monotonic())
                                    if observed_at is None else observed_at)
        if self._native_ledger.frame is None or self._native_ledger.frame.observed_at < self._native_observed_at:
            self._native_observe_output(channels,self._native_observed_at)
        if len(channels) != 4:
            raise RuntimeError("Expected exactly four controller channels")
        # Invalid unused readings remain null, never zero or non-JSON NaN.
        # The interlock still validates all four identities and disable flags.
        channels = [dict(channel) if isinstance(channel, dict) else channel for channel in channels]
        for channel in channels:
            if isinstance(channel, dict) and not self._sensor_valid(channel):
                channel["pv"] = None
                channel["sensor_error"] = channel.get("sensor_error") or "Invalid sensor reading"
        self.supervisor.observe_outputs(channels)
        stamp = now()
        with self.lock:
            self.channels = [dict(c, name=NAMES[i], unit="°C" if i < 2 else "%RH", updated_at=stamp) for i, c in enumerate(channels)]
            if self.stop_confirmed and not all(c["output_disabled"] for c in channels):
                self.stop_confirmed = False
                self.stop_results = [dict(channel=c["id"], confirmed=bool(c["output_disabled"]), error="Output state changed after stop") for c in channels]

    def runs(self):
        result = []
        for path in self._metadata_paths():
            try:
                result.append(read_json(path))
            except (OSError, ValueError):
                continue
        return sorted(result, key=lambda x: x.get("started_at", ""), reverse=True)[:100]

    def state(self):
        with self.lock:
            state = dict(mode=self.mode, connected=self.connected, port=self.port, baudrate=self.baudrate, address=self.address, recording=self.recording, channels=self.channels, bindings=self.bindings, error=self.error, samples=self.samples[-1800:], events=self.events[-80:], safety=dict(stop_supported=True, hardware_verified=False, emergency_latched=self.emergency.is_set(), stop_confirmed=self.stop_confirmed, stop_results=self.stop_results, message="Software interlock and sequential output shutdown require communication. Use a hardware interlock and emergency stop for physical protection."))
            state.update(port_selection=self.port_selection, connection_lost=self.connection_lost)
            state.update(storage_warning=self.storage_warning, storage_buffered_samples=len(self._pending_samples), storage_lost_samples=self._lost_samples)
            state["feedback_timing"] = dict(self.feedback_timing, revision=self.feedback_timing_revision)
            state["feedback_timing_warning"] = self.feedback_timing_warning
            directory = self._run_directory(self.run["id"]) if self.run else self.data_dir
            state.update(storage_location=str(directory.resolve()), storage_using_backup=bool(self.run and self.run.get("storage_using_backup")))
            profile_warning = " ".join(self.run.get("hardware_profile", {}).get("warnings", [])) if self.recording and self.run else ""
            unused_warning = self._unused_sensor_warning()
            combined_warning = " ".join(value for value in (profile_warning, self.profile_restore_warning, unused_warning) if value)
            state.update(control_warning=combined_warning or None, profile_warning=profile_warning or None,
                         profile_restore_warning=self.profile_restore_warning, unused_sensor_warning=unused_warning)
            # Detach nested records while their writers hold this same lock.
            # Native JSON serialization may occur much later on another thread.
            state = copy.deepcopy(state)
            state["run"] = copy.deepcopy(self.run.copy()) if self.run is not None else None
        state["target_transition"] = self.target_transition_state()
        state["runs"] = self.runs()
        state["control_running"] = self.control_owned and not self.emergency.is_set()
        state["active_control_algorithm"] = self.active_control_algorithm
        state["control_update_result"] = copy.deepcopy(self.control_update_result)
        state["interlock"] = self.supervisor.snapshot(time.monotonic())
        state["compressor"] = self.supervisor.compressor_state(time.monotonic())
        state["compressor"]["available"] = bool(state["compressor"]["available"] and self.connected
            and not self.recording and not self.control_owned and not self.emergency.is_set()
            and not self.pending_stops and not self._stopping)
        state["safety"]["readback_verified"] = self.readback_verified
        state["safety"]["idle_outputs_disabled"] = self.idle_safe_monitor and self.stop_confirmed
        state["safety"]["reset_allowed"] = not self.pending_stops and not self._stopping and not self.recording and not self.control_owned and (not self.connected or self.stop_confirmed)
        state["safety"]["override_allowed"] = self.connected and self.controller is not None and self.emergency.is_set() and not self.pending_stops and not self._stopping and not self.recording
        return state

    def _apply_feedback_timing(self, values):
        """Apply data-only preferences to retained brains without resetting clocks."""
        for pair in unique_pairs(self.supervisor):
            control = pair.control
            if control is None:
                continue
            configure = getattr(control, "configure_feedback_timing", None)
            if callable(configure):
                configure(values)
            else:
                for name, value in values.items():
                    setattr(control, name, value)

    def update_feedback_timing(self, values):
        values = validate_feedback_timing(values)
        with self.operations, self.lock:
            if self.pending_stops or self._stopping or self.done.is_set():
                raise ValueError("Wait for the current Stop or close operation to finish")
            if values == self.feedback_timing:
                return self.state()
            previous = dict(self.feedback_timing)
            revision = self.feedback_timing_revision + 1
            # Persistence is required before accepting the operator change.
            # No parameter write, enable, reset, transition or Start is issued.
            saved = dict(schema=1, revision=revision, values=values, updated_at=now())
            dump_json(self.data_dir / "feedback-timing.json", saved)
            try:
                self._apply_feedback_timing(values)
            except Exception:
                self._apply_feedback_timing(previous)
                dump_json(self.data_dir / "feedback-timing.json", dict(
                    schema=1, revision=self.feedback_timing_revision, values=previous, updated_at=now()))
                raise
            self.feedback_timing = dict(values)
            self.feedback_timing_revision = revision
            self.feedback_timing_warning = None
            if self.run is not None and self.recording:
                self.run.setdefault("feedback_timing_history", []).append(dict(
                    revision=revision, timestamp=now(), values=dict(values),
                    elapsed_s=round(max(0., time.monotonic()-self.started_mono), 3)))
            self.event("info", "Minimum OFF waits updated live; existing OFF clocks, adaptive waits and protection remain in effect.")
        return self.state()

    def connect(self, data, _safe_reconnect=False):
        mode = data.get("mode", "simulation")
        if mode not in ("simulation", "serial"):
            raise ValueError("Unknown connection mode")
        port = str(data.get("port", "COM3"))
        if not re.fullmatch(r"COM[1-9][0-9]{0,3}", port, re.I):
            raise ValueError("Select a valid COM port")
        baud, address = int(data.get("baudrate", 9600)), int(data.get("address", 1))
        if baud not in (1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200) or not 1 <= address <= 247:
            raise ValueError("Invalid baud rate or device address")
        with self.operations:
            if self._stopping:
                raise ValueError("Wait for Stop and profile restoration before changing the connection")
            if self.recording or (self.control_owned and not _safe_reconnect):
                raise ValueError("Stop the current run before changing the connection")
            if self.control_owned and (port != self.port or address != self.address):
                raise ValueError("Stop the previous controller before choosing a different device")
            if self.emergency.is_set() and not _safe_reconnect:
                raise ValueError("Check the stop results and reset the stop lock before reconnecting")
            self._invalidate_native_context('connection_change', end_session=True)
            if self.controller:
                self.controller.close()
            self.connected = False
            self.controller = None
            self.mode, self.port, self.baudrate, self.address = mode, port, baud, address
            self.stop_confirmed, self.stop_results = False, []
            self.idle_safe_monitor = False
            self.readback_verified = False
            self.supervisor.reset()
            self._bind_interlock_device()
            if mode == "serial":
                # Port/model/profile values are not a unique hardware identity.
                # A new handle needs fresh OFF proof before its next ON floor.
                self.supervisor.invalidate_output_off_proof()
            try:
                device = SimulationController() if mode == "simulation" else self.factory(port, baudrate=baud, address=address)
                if hasattr(device, "read_retry_allowed"):
                    device.read_retry_allowed = lambda: not self.emergency.is_set()
                device.native_readback_observer = self._native_observe_output
                device.connect()
                if mode == 'serial':
                    self._native_context.opened()
                    self._native_ledger.invalidate_continuity(self._native_context.session_id)
                self.controller = device
                self._accept(device.read_snapshot())
                self.connected = True
                self.connection_lost = False
                self.port_selection = "manual"
                self.error = None
                self.samples = []
                if not _safe_reconnect:
                    self.event("info", "Preview connected" if mode == "simulation" else f"Read-only connection: {port}, {baud} baud, address {address}. No settings changed.")
            except Exception as exc:
                self._invalidate_native_context('connection_failed', end_session=True)
                if "device" in locals():
                    device.close()
                self.error = str(exc)
                self.event("error", f"Connection failed: {exc}")
                if not _safe_reconnect:
                    self._rehydrate_profile_restore_warning()
                raise
        # Startup must issue the output-disable commands before audit/history
        # disk I/O. connect_and_stop publishes the complete state afterwards.
        if not _safe_reconnect:
            self._rehydrate_profile_restore_warning()
        return None if _safe_reconnect else self.state()

    def connect_and_stop(self, data=None):
        """Explicitly authorized startup: connect the known device, then safe off.

        This never writes SP or enables any output. A failed readback latches the
        stop state. Reconnecting the same device is allowed to recover a broken
        serial handle and retry shutdown, even while the stop lock remains set.
        """
        connection = dict(data or {})
        connection["mode"] = "serial"
        if str(connection.get("port", "")).upper() == "AUTO":
            return self._discover_and_stop(connection)
        with self.operations:
            try:
                self.connect(connection, _safe_reconnect=True)
                self.control_owned = True
                confirmed = self._stop_device_locked("startup_safe_off")
                if not confirmed:
                    self.emergency.set()
                    raise RuntimeError(self.error or "Initial output shutdown was not confirmed")
                self.readback_verified = True
                self.idle_safe_monitor = True
                # Idle status belongs on the channel tiles. Keep the larger
                # stop panel for explicit stops/faults rather than every boot.
                if not self.emergency.is_set():
                    self.stop_results = []
                self.event("info", "Connected. All four outputs are disabled; enter targets and press Start.")
            except Exception as exc:
                self.error = str(exc)
                self.event("error", f"Startup connection failed: {exc}")
                raise
            finally:
                self._rehydrate_profile_restore_warning()
                self._recover_profile_after_safe_off()
        return self.state()

    def _discover_and_stop(self, connection):
        """Discover on USB, then confirm off; never restore a previous run.

        A serial-less adapter cannot establish a unique physical identity. If
        its previous COM disappears, accept only a sole model-verified KCM;
        otherwise an unconfirmed old controller cannot be abandoned.
        """
        baud, address = int(connection.get("baudrate", self.baudrate)), int(connection.get("address", self.address))
        if baud not in (1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200) or not 1 <= address <= 247:
            raise ValueError("Invalid baud rate or device address")
        with self.operations:
            if self._stopping:
                raise ValueError("Wait for Stop and profile restoration before changing the connection")
            if self.recording:
                raise ValueError("Stop the current run before changing the connection")
            if self.control_owned and (self.mode != "serial" or address != self.address):
                raise ValueError("Stop the previous controller before choosing a different device")
            old_port, old_owned = self.port, self.control_owned
            carry = self.supervisor.cooldowns(time.monotonic())
            for pair in self.supervisor.pairs:
                if pair.may_be_active or pair.active_channel is not None:
                    carry[pair.name] = self.supervisor.deadtime_s
            # COM renumbering must not bypass a recently persisted off interval.
            # Without a unique USB serial, conservative carryover is preferable
            # to incorrectly treating a new COM number as a cold controller.
            stamp = time.time()
            for key, record in self.cooldown_records.items():
                if key.startswith("serial:") and key.endswith(f":{address}") and isinstance(record, dict):
                    for pair in carry:
                        deadline = record.get(pair)
                        if isinstance(deadline, (float, int)) and not isinstance(deadline, bool) and math.isfinite(deadline):
                            carry[pair] = max(carry[pair], min(self.supervisor.deadtime_s, max(0., deadline - stamp)))
            if self.controller:
                self.controller.close()
            self.controller = None
            self.connected = False
            self.readback_verified = self.idle_safe_monitor = False
            self.stop_confirmed, self.stop_results = False, []
            self.mode, self.port_selection = "serial", "auto"
            # A failed scan must retain the operator's chosen settings for
            # hot-plug retries. Keep the last working link when a stop is unconfirmed.
            if not old_owned:
                self.baudrate, self.address = baud, address
            try:
                ports = usb_ports()
                device, info, channels = discover_controller(self.factory, baud, address, ports=ports, preferred=old_port)
                if old_owned and info.device.upper() != old_port.upper() and any(p.device.upper() == old_port.upper() for p in ports):
                    device.close()
                    raise ValueError("The previous controller is still present and its stop is unconfirmed. Retry its stop before switching devices.")
                self.controller = device
                self._native_context.opened()
                self._native_ledger.invalidate_continuity(self._native_context.session_id)
                device.native_readback_observer = self._native_observe_output
                self.port, self.baudrate, self.address = info.device, baud, address
                if hasattr(device, "read_retry_allowed"):
                    device.read_retry_allowed = lambda: not self.emergency.is_set()
                self.supervisor.reset()
                self._bind_interlock_device()
                self.supervisor.invalidate_output_off_proof()
                self.supervisor.restore_cooldowns(carry, time.monotonic())
                self._accept(channels)
                self.connected = True
                self.control_owned = True
                if not self._stop_device_locked("reconnected_safe_off"):
                    self.emergency.set()
                    raise RuntimeError(self.error or "Initial output shutdown was not confirmed")
                self.readback_verified = self.idle_safe_monitor = True
                self.connection_lost = False
                self.error = None
                self.samples = []
                if not self.emergency.is_set():
                    self.stop_results = []
                self.event("info", f"Controller detected on {self.port}. All four outputs are disabled; press Start to begin.")
            except Exception as exc:
                self.connection_lost = True
                self.error = str(exc)
                # Repeated disconnected retries should not grow the audit log.
                if getattr(self, "_discovery_error", None) != self.error:
                    self.event("error", f"Automatic connection failed: {exc}")
                self._discovery_error = self.error
                raise
            finally:
                self._rehydrate_profile_restore_warning()
                self._recover_profile_after_safe_off()
            self._discovery_error = None
        return self.state()

    def disconnect(self):
        with self.operations:
            if self._stopping:
                raise ValueError("Wait for Stop and profile restoration before disconnecting")
            if self.recording or self.control_owned:
                raise ValueError("Stop & Save before disconnecting")
            if self.controller:
                self.controller.close()
            self.controller, self.connected = None, False
            self.stop_confirmed = False
            self.idle_safe_monitor = False
            self.event("info", "Disconnected. Disconnecting communication alone does not stop device outputs.")
        return self.state()

    def _ready(self):
        if self._stopping:
            raise ValueError("Stop and profile restoration are still in progress")
        if not self.connected or self.controller is None:
            raise ValueError("Connect a device first")
        if self.emergency.is_set():
            raise ValueError("Stop lock active. Check the outputs, then reset the lock.")

    def _validate_targets(self, data, *, allow_empty=False):
        values = data.get("setpoints")
        if not isinstance(values, list) or len(values) != 4:
            raise ValueError("Provide shared targets; use null for both channels of an unused pair")
        if any(v is not None and (isinstance(v, bool) or not isinstance(v, (float, int)) or not math.isfinite(v)) for v in values):
            raise ValueError("Targets must be finite numbers")
        bindings = data.get("bindings", dict(temperature=True, humidity=True))
        if not isinstance(bindings, dict) or any(type(bindings.get(k)) is not bool for k in ("temperature", "humidity")):
            raise ValueError("Invalid target binding configuration")
        if not bindings["temperature"] or not bindings["humidity"]:
            raise ValueError("Targets are always linked within each pair")
        if values[0] != values[1] or values[2] != values[3]:
            raise ValueError("Use one temperature target and one humidity target")
        if not allow_empty and values[0] is None and values[2] is None:
            raise ValueError("Enter at least one target")
        for i, (value, channel) in enumerate(zip(values, self.channels)):
            if value is None:
                continue
            params = channel.get("parameters", {})
            low, high = params.get("psl", -199.9), params.get("psh", 999.9)
            if i >= 2:
                low, high = max(low, 0), min(high, 100)
            decimals = channel.get("decimals", 1)
            if not low <= value <= high:
                raise ValueError(f"CH{i+1} target must be between {low} and {high}")
            if abs(round(value, decimals) - value) > 1e-8:
                raise ValueError(f"CH{i+1} supports {decimals} decimal places")
        return values, bindings

    @staticmethod
    def _sensor_valid(channel):
        return (not channel.get("sensor_error") and not isinstance(channel.get("pv"), bool)
                and isinstance(channel.get("pv"), (int, float)) and math.isfinite(channel["pv"]))

    @staticmethod
    def _health_indices(targets=None, engine="legacy"):
        if engine == "legacy" or targets is None:
            return range(4)
        return [index for index in range(4) if targets[index // 2 * 2] is not None]

    def _sensors_healthy(self, targets=None, engine="legacy"):
        if any(not self._sensor_valid(self.channels[index]) for index in self._health_indices(targets, engine)):
            raise RuntimeError("Sensor fault or invalid reading. Control cannot continue.")

    def _unused_sensor_warning(self):
        idle = not self.recording and not self.control_owned
        if not idle and (not self.run or self.run.get("control_engine", "legacy") == "legacy"):
            return None
        targets = [None] * 4 if idle else self.run["setpoints"]
        warnings = []
        for name, offset in (("Temperature", 0), ("Humidity", 2)):
            if targets[offset] is None and any(not self._sensor_valid(channel) for channel in self.channels[offset:offset + 2]):
                warnings.append(f"{name} sensor unavailable; {name.lower()} control is off.")
        return " ".join(warnings) or None

    @staticmethod
    def _metadata_profile(metadata):
        pending = metadata.get("target_update_pending", {})
        profile = metadata.get("hardware_profile")
        if isinstance(pending, dict) and not pending.get("not_applied") and pending.get("hardware_profile"):
            profile = pending["hardware_profile"]
        if isinstance(profile, dict):
            profile = copy.deepcopy(profile)
            if isinstance(metadata.get("profile_restoration"), dict):
                # A failed Apply can leave its plan in the journal. Retain the plan's
                # inventory, but verify Stop against the committed restoration target.
                committed = metadata.get("hardware_profile") or {}
                if "restore_setpoints" in committed:
                    profile["restore_setpoints"] = copy.deepcopy(committed["restore_setpoints"])
                profile["restoration"] = copy.deepcopy(metadata["profile_restoration"])
        return profile

    @staticmethod
    def _profile_record_time(metadata, profile):
        restoration = profile.get("restoration") or {}
        values = [metadata.get("started_at"), restoration.get("completed_at"), restoration.get("requested_at")]
        stamps = []
        for value in values:
            try:
                stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
                if stamp.tzinfo is not None:
                    stamps.append(stamp.timestamp())
            except (AttributeError, TypeError, ValueError):
                pass
        return max(stamps, default=float("-inf"))

    def _rehydrate_profile_restore_warning(self):
        """Recover the newest relevant durable restoration state, without I/O to hardware.

        A modern write intent without a verified restoration is unresolved even
        after a crash. An old failure does not outlive a later verified restore.
        This runs after startup safe-off, including failed discovery, so disk
        reads can never delay the first output-disable attempt.
        """
        scope = (self.mode, self.address)
        if self._profile_warning_scope != scope:
            self.profile_restore_warning = None
            self._profile_warning_scope = scope
        if self.mode != "serial":
            return
        try:
            records = [read_json(path) for path in self._metadata_paths()]
            # A failed save must not let an older successful journal erase a
            # newer in-memory warning during a manual reconnect.
            if self.run is not None:
                records.append(copy.deepcopy(self.run))
            candidates = []
            for metadata in records:
                if not isinstance(metadata, dict):
                    raise ValueError("A saved run is not an object")
                profile = self._metadata_profile(metadata)
                if not isinstance(profile, dict) or profile.get("control_engine") not in ("classic", "software"):
                    continue
                identity = profile.get("identity") or {}
                if any(identity.get(key) != value for key, value in (("mode", "serial"), ("model", 104), ("address", self.address))):
                    continue
                candidates.append((self._profile_record_time(metadata, profile),
                                   metadata.get("id", ""), profile.get("sequence", 0), profile))
            if not candidates:
                return
            profile = max(candidates, key=lambda row: row[:3])[3]
            if restoration_is_verified(profile):
                self.profile_restore_warning = None
                return
            restoration = profile.get("restoration") or {}
            message = restoration.get("warning")
            self.profile_restore_warning = (message if isinstance(message, str) and message else
                "Previous controller settings restoration is unconfirmed. Check the saved profile before using the previous app.")
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            self.profile_restore_warning = f"Previous controller settings restoration could not be verified: {exc}"

    def _recover_profile_after_safe_off(self):
        """Reconcile an interrupted restore only after fresh idle all-off proof.

        Startup shutdown always precedes journal I/O. Restoration validates
        identity, known SP/HY and all four disable flags before parameter writes;
        it never resumes outputs and never runs in an experiment.
        """
        if (not self.profile_restore_warning or self.mode != "serial" or not self.connected
                or not self.stop_confirmed or self.recording or self.control_owned
                or self._stopping or self.controller is None):
            return
        try:
            candidates = []
            for path in self._metadata_paths():
                metadata = read_json(path)
                profile = self._metadata_profile(metadata)
                if not isinstance(profile, dict) or profile.get("control_engine") not in ("classic", "software"):
                    continue
                identity = profile.get("identity", {})
                if any(identity.get(k) != v for k,v in (("mode","serial"),("model",104),("address",self.address))):
                    continue
                candidates.append((self._profile_record_time(metadata,profile), metadata.get("id",""), metadata, profile))
            if not candidates:
                return
            _, _, record, profile = max(candidates, key=lambda item:item[:2])
            if restoration_is_verified(profile):
                self.profile_restore_warning = None
                return
            if not profile.get("restore_on_stop"):
                return
            # The most recent interrupted Apply may contain the last durable
            # write plan. Keep both plans for known-value verification.
            with self.write_gate:
                self._restore_profile_hardware(record)
            with self.log_lock:
                self._write_run_json(record["id"], "run.json", record)
            if self.profile_restore_warning is None:
                self.event("info", "Previous controller settings recovered after fresh four-channel off confirmation.")
            else:
                self.event("warning", self.profile_restore_warning)
        except Exception as exc:
            self.profile_restore_warning = f"Settings recovery is pending: {exc}"
            self.event("warning", self.profile_restore_warning)

    def _profile_history(self):
        """Find the newest complete HY lineage without relying on USB location.

        Read the complete metadata inventory, not the 100-item UI history. A
        skipped inaccessible record could hide an original HY backup, so refuse
        a new profile before writes rather than silently inventing a baseline.
        Recovery locations override primary paths through _metadata_paths().
        """
        identity = device_identity(self.channels, self.mode, self.address)
        candidates = []
        try:
            paths = self._metadata_paths()
            for path in paths:
                metadata = read_json(path)
                if not isinstance(metadata, dict):
                    raise ProfileError("A run's saved metadata is not an object")
                profile = self._metadata_profile(metadata)
                if profile is None:
                    continue  # Legacy records never changed HY.
                if not isinstance(profile, dict) or not isinstance(profile.get("identity"), dict):
                    raise ProfileError("An existing control profile is incomplete; original HY cannot be inferred")
                saved_identity = profile["identity"]
                if any(saved_identity.get(key) != identity.get(key) for key in ("mode", "model", "address")):
                    continue
                candidates.append((self._profile_record_time(metadata, profile), metadata.get("id", ""), profile))
        except (OSError, ValueError, TypeError) as exc:
            raise ProfileError(f"Control profile history could not be verified. No settings were written: {exc}") from exc
        if not candidates:
            return None
        _, run_id, profile = max(candidates, key=lambda item: (item[0], item[2].get("sequence", 0), item[1]))
        result = copy.deepcopy(profile)
        result.setdefault("run_id", run_id)
        result.setdefault("original_run_id", run_id)
        return result

    def start(self, data):
        if data.get("operation", "experiment") != "experiment":
            raise ValueError("Use Advanced standalone cooling outside an experiment")
        return self._start_operation(data, operation="experiment")

    def start_cooling(self, data):
        """Explicit idle-only one-shot cooling; never an experiment option."""
        target = data.get("temperature")
        return self._start_operation(dict(setpoints=[target, target, None, None],
            control_engine="software", control_mode="single"), operation="cooling")

    def _stage_observation_handover(self, values, control_engine, control_mode, operation):
        if self._handover_run is None or self._handover_consumed:
            return None
        self._handover_consumed = True
        try:
            if operation != "experiment":
                raise ValueError("Observation handover is available only for a new Hold experiment")
            staged = load_observations(self._run_directory(self._handover_run), self._handover_run,
                channels=copy.deepcopy(self.channels), mode=self.mode, port=self.port, address=self.address,
                engine=control_engine, targets=list(values), control_mode=control_mode,
                now_utc=time.time(), now_mono=time.monotonic())
            staged["record"] = dict(staged["provenance"], status="validated")
            return staged
        except Exception as exc:
            message = f"Prior observations were not imported: {exc}. Starting with fresh feedback state."
            self.event("warning", message)
            return dict(record=dict(source_run_id=self._handover_run, status="skipped", reason=str(exc)))

    def _seed_observation_handover(self, staged, metadata):
        if staged is None or not staged.get("observations"):
            return
        try:
            pair = self.supervisor.pairs[1]
            original = pair.control
            candidate = copy.deepcopy(original)
            seed = getattr(candidate, "seed_drying_observations", None)
            if not callable(seed):
                raise ValueError("The active algorithm does not support observation handover")
            result = seed(staged["observations"])
            if not isinstance(result, dict) or result.get("accepted") is not True:
                raise ValueError(result.get("reason", "Observation evidence was not accepted") if isinstance(result, dict) else "Invalid handover result")
            if any(getattr(candidate, key) != getattr(original, key)
                   for key in ("integral", "credit", "direction", "last_transition")):
                raise ValueError("Observation seeding changed protected actuation timing or effort state")
            pair.control = candidate
            metadata["control_handover"].update(status="seeded", result=copy.deepcopy(result))
        except Exception as exc:
            metadata["control_handover"].update(status="skipped", reason=str(exc))

    def _start_operation(self, data, *, operation):
        with self.operations:
            with self.lock:
                expected_intent = data.get("_expected_stop_intent_revision")
                if expected_intent is not None and (type(expected_intent) is not int
                        or expected_intent != self.stop_intent_revision):
                    raise ValueError("A newer stop request superseded this Start")
                self._ready()
            local_command_id = data.get("_local_command_id")
            if local_command_id is not None and not plain_command_id(local_command_id):
                raise ValueError("Invalid local Start command identifier")
            if self.recording or self.control_owned:
                raise ValueError("A run is active. Stop & Save before starting another.")
            if operation == "cooling":
                remaining = self.supervisor.compressor_state()["remaining_s"]
                if remaining > 0:
                    raise ValueError(f"Compressor restart protection: wait {math.ceil(remaining)} seconds")
            self._target_transition = TargetTransition()
            if self.run is not None:
                self.ensure_run_saved(self.run["id"])
            control_mode = data.get("control_mode", "single")
            if control_mode not in ("single", "hold"):
                raise ValueError("Choose Single Test or Hold")
            # Missing engine is compatibility for the previous local API only.
            # The current UI always explicitly selects Classic or Software.
            control_engine = data.get("control_engine", "legacy")
            if control_engine not in ("legacy", "classic", "software"):
                raise ValueError("Choose Classic or Software control")
            self._invalidate_native_context('start_profile_verification')
            self.controller.read_parameters()
            self._accept(self.controller.read_snapshot())
            values, bindings = self._validate_targets(data)
            self._sensors_healthy(values, control_engine)
            if operation == "cooling":
                if values[0] >= (self.channels[0]["pv"] + self.channels[1]["pv"]) / 2:
                    raise ValueError("Cooling target must be below the current average temperature")
                profile = plan_cooling_profile(self.channels, values[0], mode=self.mode,
                    address=self.address, previous_profile=self._profile_history())
            else:
                profile = plan_profile(self.channels, values, control_engine, mode=self.mode,
                                       address=self.address, previous_profile=self._profile_history())
            handover = self._stage_observation_handover(values, control_engine, control_mode, operation)
            run_id = eastern_now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
            profile.update(run_id=run_id, original_run_id=profile.get("original_run_id") or run_id)
            operating = profile["operating_setpoints"]
            algorithm = self.active_control_algorithm if control_engine != "legacy" else "legacy-hysteresis-v1"
            metadata = dict(id=run_id, started_at=now(), ended_at=None, mode=self.mode, port=self.port if self.mode == "serial" else None, address=self.address, setpoints=list(values), bindings=bindings, samples=0, status="preparing", parameters_before=copy.deepcopy(self.channels), note="Paired user targets are separate from fixed actuator SP. Classic uses channel feedback; Software uses pair averages. Only SP/HY are profiled; PID, calibration, direction and alarms are preserved. After confirmed all-output Stop, original HY and last accepted logical targets are restored and independently verified.")
            metadata["enabled_pairs"] = dict(temperature=values[0] is not None, humidity=values[2] is not None)
            metadata["feedback_timing"] = dict(self.feedback_timing, revision=self.feedback_timing_revision)
            if local_command_id is not None:
                metadata["start_command_id"] = local_command_id
            if handover is not None:
                metadata["control_handover"] = copy.deepcopy(handover["record"])
            metadata["control_basis"] = profile["feedback_basis"]
            metadata.update(control_mode=control_mode, control_engine=control_engine,
                            operation=operation, compressor_policy="standalone_only_300s_restart",
                            control_algorithm="standalone-cooling-v1" if operation == "cooling" else algorithm, operating_setpoints=list(operating),
                            hardware_profile=profile, target_revision=0, target_history=[])
            metadata["algorithm_history"] = [dict(status="initial", algorithm_version=metadata["control_algorithm"],
                sha256=self.active_control_sha256, timestamp=metadata["started_at"],
                timestamp_eastern=eastern_iso(metadata["started_at"]), elapsed_s=0., state_schema=1)]
            metadata.update(time_zone=DISPLAY_TIME_ZONE, started_at_eastern=eastern_iso(metadata["started_at"]),
                            record_schema_version=2,
                            output_state_definition="commanded_on: software direction request; disabled: controller HOUT readback; output: controller-reported percentage; reported_on: HOUT permits output and reported percentage > 0. These are not independent contact sensors.")
            metadata["record_field_definitions"] = dict(
                timestamp="ISO 8601 UTC instant; canonical ordering and interval reference",
                timestamp_eastern="The same instant in America/New_York, including its DST-aware UTC offset",
                pair_mean="Arithmetic average of two valid unfiltered channel PV readings in every engine",
                target="Paired user intent; independent of fixed actuator operating SP",
                feedback_pv="Control feedback: active channel PV in Classic, pair mean in Software",
                filtered_pv="Controller-filtered selected feedback, not display smoothing",
                predicted_pv="Predicted selected feedback, not a measured value",
                response_status="Provisional prior or observed response, not a probability or proof of physical accuracy")
            metadata["record_field_definitions"].update(
                valid="Fresh structurally valid controller frame; unused sensors may independently be invalid",
                sensor_valid="Per-channel finite PV without a sensor error, within a valid frame",
                pair_valid="Both unfiltered readings valid for this pair; independent of whether this pair controls")
            # Check durable recording storage before the first hardware mutation.
            directory = self._initialize_run_storage(run_id, metadata)
            if profile.get("baseline_adoption"):
                self.event("info", "Controller parameter baseline adopted after verified restoration; original HY is unchanged. Current PID, direction and SP limits were revalidated.")
            self._preparing_run = metadata
            changed = []
            changed_hy = []
            try:
                self.control_owned = True
                self.idle_safe_monitor = False
                self._prepare_native_lifecycle(control_engine,operation)
                with self.write_gate:
                    self._accept(self.supervisor.prepare(self.controller, values, time.monotonic(), mode=control_mode,
                                                        control_engine=control_engine, operating_setpoints=operating,
                                                        operation=operation))
                    self._apply_feedback_timing(self.feedback_timing)
                    self._seed_observation_handover(handover, metadata)
                if handover is not None and handover.get("observations"):
                    seeded = metadata["control_handover"]["status"] == "seeded"
                    self.event("info" if seeded else "warning",
                        f"Imported {len(handover['observations'])} recent raw observations from {self._handover_run}; normal Start still controls all output permissions."
                        if seeded else f"Prior observations were not imported: {metadata['control_handover'].get('reason')}. Fresh feedback state retained.")
                for i in profile["changed_hysteresis_channels"]:
                    with self.write_gate:
                        if self.emergency.is_set():
                            raise InterlockInterrupted("Start interrupted by a stop request")
                        self.controller.set_hysteresis(i, profile["hysteresis"][i - 1])
                        changed_hy.append(i)
                        if self.emergency.is_set():
                            raise InterlockInterrupted("Start interrupted by a stop request")
                for i, value in enumerate(operating, 1):
                    if value is None:
                        continue
                    with self.write_gate:
                        if self.emergency.is_set():
                            raise RuntimeError("Start interrupted by a stop request")
                        if self.channels[i-1]["sp"] != value:
                            self.controller.set_setpoint(i, value)
                            changed.append(i)
                    if i in changed:
                        self.event("info", f"CH{i} operating SP written: {value}; logical target {values[i - 1]} ({self.mode})")
                if self.emergency.is_set():
                    raise RuntimeError("Start interrupted by a stop request")
                self.controller.read_parameters()
                self._accept(self.controller.read_snapshot())
                self._sensors_healthy(values, control_engine)
                profile = verify_profile(profile, self.channels)
                self._native_context.verified(self.channels, time.monotonic(),
                    parameters_received_at=getattr(self.controller, 'last_parameters_received_at', None))
                metadata["hardware_profile"] = profile
                if self.emergency.is_set():
                    raise RuntimeError("Start interrupted by a stop request")
                with self.write_gate:
                    self._accept(self.supervisor.arm(self.controller, time.monotonic()))
                with self.lock:
                    if self.emergency.is_set():
                        raise RuntimeError("Start interrupted by a stop request")
                    # Acceptance and its restoration target form one state
                    # commit with respect to the independent Stop intent latch.
                    profile["restore_setpoints"] = list(profile["accepted_restore_setpoints"])
                    metadata.update(status="recording", started_at=now(), changed_channels=changed,
                                    changed_hysteresis_channels=changed_hy, parameters_after=copy.deepcopy(self.channels))
                    metadata["started_at_eastern"] = eastern_iso(metadata["started_at"])
                    metadata["target_history"] = [dict(revision=0, timestamp=metadata["started_at"], timestamp_eastern=eastern_iso(metadata["started_at"]), time_zone=DISPLAY_TIME_ZONE,
                                                       elapsed_s=0., setpoints=list(values), enabled_pairs=dict(metadata["enabled_pairs"]),
                                                       operating_setpoints=list(operating), control_engine=control_engine,
                                                       control_algorithm=algorithm, hardware_profile=copy.deepcopy(profile))]
                    self.run, self.recording = metadata, True
                    self.started_mono = time.monotonic()
                    self.samples = []
                    self.bindings = bindings
                    self.stop_confirmed, self.stop_results = False, []
                    self.error = None
                    self._lost_samples = 0
                self._activate_native_start(metadata,control_engine,operation)
                self._storage_issue("loss")
                self._sample()
                for warning in profile.get("warnings", []):
                    self.event("warning", warning)
                self.event("info", f"Run {run_id} started. CSV saves every sample. No fixed startup delay; any remaining off interval is preserved.")
            except Exception as exc:
                metadata.update(status="failed", ended_at=now(), error=str(exc), changed_channels=changed,
                                changed_hysteresis_channels=changed_hy)
                self.error = f"Start failed: {exc}. Targets may have changed on channels {changed}; all-output shutdown attempted."
                self.emergency.set()
                self._stop_device_locked("start_failed")
                try:
                    self._write_run_json(run_id, "run.json", metadata)
                except OSError:
                    pass
                self.event("error", self.error)
                raise RuntimeError(self.error) from exc
            finally:
                self._preparing_run = None
        return self.state()

    def target_transition_state(self):
        with self.lock:
            return self._target_transition.snapshot()

    def dismiss_target_transition_hint(self, identifier):
        with self.lock:
            return self._target_transition.dismiss(identifier)

    def _transition_binding(self, transition, *, require_revision=True):
        run = self.run or {}
        return (not self.emergency.is_set() and not self.pending_stops and not self._stopping
                and self.recording and self.control_owned and transition is self._target_transition
                and transition.phase != "cancelled"
                and transition.run_id == run.get("id")
                and transition.session_id == self._native_ledger.session_id
                and transition.stop_revision == self.stop_intent_revision
                and (not require_revision or transition.revision == run.get("target_revision")))

    def _transition_service(self):
        transition = self._target_transition
        if not transition.active:
            return
        if not self._transition_binding(transition):
            transition.cancel()
            return
        # Every stage decision requires all four genuine, fresh sensor values,
        # even while the effective humidity group is disabled for cooling.
        air = air_state(self.channels, self._native_observed_at, time.monotonic())
        candidate = copy.deepcopy(transition)
        effective = candidate.observe(air)
        if effective is None:
            with self.lock:
                if self._transition_binding(transition):
                    self._target_transition = candidate
            return
        # No queued command and no recursive public Apply. The same existing
        # durable transaction verifies the original run/session/Stop/revision
        # again immediately before any profile write.
        with self.lock:
            if not self._transition_binding(transition):
                return
            self._target_transition = candidate
        result = self._apply_effective_targets(dict(setpoints=effective), transition=candidate)
        if result.get("target_update_rejected"):
            raise RuntimeError("Protected cooling stage could not be verified: " + result["target_update_rejected"])
        candidate.dry_only = candidate.active and candidate.phase == "pre_dry"

    def update_targets(self, data):
        # Any newer user Apply invalidates automatic stage work before waiting
        # for operations or I/O. Only a newly verified plan may arm it again.
        with self.lock:
            self._validate_targets(data, allow_empty=True)
            run = self.run or {}
            if any(key in data and data[key] != run.get(key) for key in ("control_mode", "control_engine")):
                raise ValueError("Stop the run before changing its mode or control engine")
            if data.get("_local_command_id") is not None and not plain_command_id(data["_local_command_id"]):
                raise ValueError("Invalid local target command identifier")
            prior_transition = copy.deepcopy(self._target_transition)
            self._target_transition.cancel()
        with self.operations:
            self._ready()
            if not self.recording or not self.control_owned or self.run is None:
                raise ValueError("Start a run before applying targets")
            values, _ = self._validate_targets(data, allow_empty=True)
            if (self.run.get("operation") != "experiment" or self.run.get("control_engine") != "software"
                    or self.run.get("control_mode") != "hold" or self.mode != "serial"
                    or not self._native_engines):
                self._target_transition.cancel()
                return self._apply_effective_targets(data)
            # Replan only from a genuine current read. OFF deadlines retain the
            # same priority as ordinary target planning reads.
            try:
                with self.write_gate:
                    if self._mist.active:
                        self._mist.read_for_regular_pending()
                    else:
                        self._accept(self.controller.read_snapshot())
                previous = list(self.run["setpoints"])
                candidate = TargetTransition()
                if values[0] is not None and values[2] is not None and previous[0] is not None and values[0] < previous[0]:
                    air = air_state(self.channels, self._native_observed_at, time.monotonic())
                    decimals = [int(c.get("decimals", 1)) for c in self.channels]
                    candidate.begin(values, previous, air, run_id=self.run["id"],
                        session_id=self._native_ledger.session_id, stop_revision=self.stop_intent_revision,
                        revision=self.run["target_revision"], temperature_step=10.**-min(decimals[:2]),
                        humidity_step=10.**-min(decimals[2:]))
            except Exception:
                self.emergency.set()
                self._stop_device_locked("target_transition_facts_failed")
                raise
            candidate.requested = list(values)
            if not candidate.active:
                candidate.effective = list(values)
            candidate.dry_only = prior_transition.dry_only or (candidate.active and candidate.phase == "pre_dry")
            with self.lock:
                self._target_transition.cancel()
                self._target_transition = candidate
            result = self._apply_effective_targets(dict(data, setpoints=candidate.effective),
                                                   transition=candidate if candidate.active else None,
                                                   requested=list(values))
            if result.get("target_update_rejected"):
                with self.lock:
                    resume = (candidate is self._target_transition and candidate.phase != "cancelled"
                              and not self.emergency.is_set())
                    candidate.cancel()
                    if resume:
                        self._target_transition = prior_transition
                return dict(self.state(), target_update_rejected=result["target_update_rejected"])
            candidate.dry_only = candidate.active and candidate.phase == "pre_dry"
            return result

    def _apply_effective_targets(self, data, *, transition=None, requested=None):
        """Apply a complete optional-target draft without ending the recording.

        Only changed pairs are suspended. Persist intent before any write; then
        acknowledge a revision only after paired SP and disable-state readback.
        A failed or interrupted transaction stops all outputs rather than
        continuing with a partially written pair.
        """
        self._invalidate_native_context('target_or_profile_edit')
        self._mist.revoke_admissions()
        with self.operations:
            self._ready()
            local_command_id = data.get("_local_command_id")
            if local_command_id is not None and not plain_command_id(local_command_id):
                raise ValueError("Invalid local target command identifier")
            if not self.recording or not self.control_owned or self.run is None:
                raise ValueError("Start a run before applying targets")
            if self.run.get("operation") == "cooling":
                raise ValueError("Stop standalone cooling before changing its target or starting an experiment")
            if "control_mode" in data and data["control_mode"] != self.run["control_mode"]:
                raise ValueError("Stop the run before changing its mode")
            control_engine = self.run.get("control_engine", "legacy")
            if "control_engine" in data and data["control_engine"] != control_engine:
                raise ValueError("Stop the run before changing its control engine")
            values, _ = self._validate_targets(data, allow_empty=True)
            values = list(values)
            if transition is not None and not self._transition_binding(transition):
                raise InterlockInterrupted("Target transition superseded")
            requested = list(transition.requested if transition is not None else
                             (data["setpoints"] if requested is None else requested))
            previous = list(self.run["setpoints"])
            changed_pairs = {name for name, index in (("temperature", 0), ("humidity", 2)) if previous[index] != values[index]}
            if not changed_pairs and requested == self.run.get("requested_setpoints", previous):
                return dict(self.state(), target_update_noop=True)
            revision = self.run["target_revision"] + 1
            pending = dict(revision=revision, requested_at=now(), elapsed_s=round(time.monotonic() - self.started_mono, 3), previous_setpoints=previous, setpoints=values, changed_pairs=sorted(changed_pairs), status="pending")
            if local_command_id is not None:
                pending.update(command_id=local_command_id, source="local_command")
            pending["requested_setpoints"] = requested
            pending["target_transition"] = self._target_transition.snapshot()
            hardware_applied = False
            hardware_touched = False
            intent_storage_failed = False
            try:
                # Read-only planning happens before the durable intent and before
                # disabling any currently active pair. Parameter errors reject
                # this edit; controller communication errors still stop safely.
                # Deadline OFF may bypass operations while intent is planned.
                # Serialize only device reads, never durable storage work.
                with self.write_gate:
                    dose = self._mist.deadline.dose
                    due_at = ((dose["deadline"] if dose["deadline"] is not None else dose["startup_end"])
                              if dose is not None else None)
                    if self._mist.deadline.off_required or (due_at is not None and time.monotonic() >= due_at):
                        self._mist.service()  # Natural OFF outranks newly admitted planning reads.
                    self.controller.read_parameters()
                    if self._mist.active:
                        # Planning FE is real power evidence too. Reuse the
                        # validated early-observation/goal-guard/edge bridge.
                        self._mist.read_for_regular_pending()
                    else:
                        self._accept(self.controller.read_snapshot())
                self._sensors_healthy(previous, control_engine)
                try:
                    self._sensors_healthy(values, control_engine)
                except RuntimeError as exc:
                    raise ProfileError("A newly selected control group has an invalid sensor; existing targets remain active") from exc
                profile = plan_profile(self.channels, values, control_engine, mode=self.mode, address=self.address,
                                       previous_profile=self.run["hardware_profile"], changed_pairs=changed_pairs)
                profile["run_id"] = self.run["id"]
                # Restoration follows the durably accepted final user request,
                # not temporary pre-dry/hold/cooling actuator setpoints.
                for offset in (0, 2):
                    if requested[offset] is not None:
                        profile["restore_setpoints"][offset:offset+2] = requested[offset:offset+2]
                        profile["accepted_restore_setpoints"][offset:offset+2] = requested[offset:offset+2]
                operating = profile["operating_setpoints"]
                pending.update(control_engine=control_engine, control_algorithm=self.run["control_algorithm"],
                               operating_setpoints=list(operating), hardware_profile=copy.deepcopy(profile),
                               requested_at_eastern=eastern_iso(pending["requested_at"]), time_zone=DISPLAY_TIME_ZONE)
                # Capture the old target just before the change, not retrospectively.
                self._sample()
                with self.log_lock:
                    with self.lock:
                        self.run["target_update_pending"] = pending
                        metadata = copy.deepcopy(self.run.copy())
                    try:
                        self._write_run_json(self.run["id"], "run.json", metadata)
                    except OSError:
                        intent_storage_failed = True
                        raise
                self._storage_issue("targetintent")
                # Only a durably accepted edit supersedes an admitted old dose.
                self._mist.cancel("apply")
                if self._mist.active:
                    with self.write_gate:self._mist.service()
                def call(method, *args):
                    if self.emergency.is_set():
                        raise InterlockInterrupted("Target update interrupted by a stop request")
                    try:
                        result = getattr(self.controller, method)(*args)
                    except Exception as exc:
                        if self.emergency.is_set():
                            raise InterlockInterrupted("Target update interrupted by a stop request") from exc
                        raise
                    if self.emergency.is_set():
                        raise InterlockInterrupted("Target update interrupted by a stop request")
                    return result
                with self.write_gate:
                    if self.emergency.is_set():
                        raise InterlockInterrupted("Target update interrupted by a stop request")
                    if transition is not None and not self._transition_binding(transition):
                        raise InterlockInterrupted("Target transition superseded before profile write")
                    hardware_touched = True
                    self._accept(self.supervisor.suspend_pairs(self.controller, changed_pairs, time.monotonic()))
                    for index in profile["changed_hysteresis_channels"]:
                        call("set_hysteresis", index, profile["hysteresis"][index - 1])
                    for name, offset in (("temperature", 0), ("humidity", 2)):
                        if name not in changed_pairs or values[offset] is None:
                            continue
                        for index in (offset, offset + 1):
                            if self.channels[index]["sp"] != operating[index]:
                                call("set_setpoint", index + 1, operating[index])
                    call("read_parameters")
                    verified_channels = call("read_snapshot")
                    profile = verify_profile(profile, verified_channels)
                    self._native_context.verified(verified_channels, time.monotonic(),
                        parameters_received_at=getattr(self.controller, 'last_parameters_received_at', None))
                    verified_channels = self.supervisor.reconfigure(self.controller, values, changed_pairs, time.monotonic(),
                                                                    operating_setpoints=operating)
                    hardware_applied = True
                    with self.lock:
                        pending["verified_setpoints"] = [channel["sp"] for channel in verified_channels]
                    self._accept(verified_channels)
                    applied = dict(revision=revision, timestamp=now(), elapsed_s=round(time.monotonic() - self.started_mono, 3), setpoints=values, enabled_pairs=dict(temperature=values[0] is not None, humidity=values[2] is not None), changed_pairs=sorted(changed_pairs),
                                   operating_setpoints=list(operating), control_engine=control_engine,
                                   control_algorithm=self.run["control_algorithm"], hardware_profile=copy.deepcopy(profile))
                    applied.update(timestamp_eastern=eastern_iso(applied["timestamp"]), time_zone=DISPLAY_TIME_ZONE)
                    if local_command_id is not None:
                        applied.update(command_id=local_command_id, source="local_command")
                    with self.lock:
                        if self.emergency.is_set():
                            raise InterlockInterrupted("Target update interrupted by a stop request")
                        self.run.update(setpoints=values, enabled_pairs=applied["enabled_pairs"], target_revision=revision,
                                        operating_setpoints=list(operating), hardware_profile=profile)
                        if transition is not None:
                            transition.accepted(revision)
                        applied["requested_setpoints"] = requested
                        applied["target_transition"] = self._target_transition.snapshot()
                        self.run["requested_setpoints"] = requested
                        self.run["target_transition"] = self._target_transition.snapshot()
                        self.run["target_history"].append(applied)
                        pending["status"] = "hardware_applied"
                        pending["hardware_applied"] = True
                        pending["hardware_profile"] = copy.deepcopy(profile)
                self._sample()
                # A durable pre-write intent already exists. A post-write
                # storage failure warns and keeps the verified pending revision
                # visible until retry commits it; it is not a controller fault.
                with self.log_lock:
                    if self._metadata_dirty or "target_update_pending" in self.run:
                        self._persist_run_metadata_locked()
                self.event("info", f"Targets applied (revision {revision}): temperature={values[0]}, humidity={values[2]}")
                for warning in profile.get("warnings", []):
                    self.event("warning", warning)
            except Exception as exc:
                if isinstance(exc, ProfileError) and not hardware_touched and not self.emergency.is_set():
                    message = f"Target change not applied: {exc}. Previous targets remain active."
                    self.event("warning", message)
                    return dict(self.state(), target_update_rejected=message)
                if intent_storage_failed and not hardware_touched and not self.emergency.is_set():
                    # Neither the old outputs nor the armed targets have been
                    # mutated. Refuse this edit alone if its intent cannot be
                    # made durable in either location; keep the experiment on
                    # its previously verified target rather than stopping it.
                    with self.lock:
                        pending.update(status="failed", error=str(exc), hardware_applied=False, not_applied=True)
                        self.run["target_update_pending"] = pending
                        self._metadata_dirty = True
                    message = "Target change not applied. Storage is unavailable; previous targets remain active."
                    self._storage_issue("targetintent", f"{message} {exc}")
                    return dict(self.state(), target_update_rejected=message)
                # Urgent shutdown happens before saving the failed update.
                interrupted = isinstance(exc, InterlockInterrupted)
                self.emergency.set()
                if not interrupted:
                    with self.lock:
                        self.run["error"] = f"Target update failed: {exc}"
                self._stop_device_locked((self.stop_requested_reason or "stopped") if interrupted else "target_update_failed")
                with self.log_lock:
                    with self.lock:
                        pending.update(status="interrupted" if interrupted else "failed", error=str(exc), hardware_applied=hardware_applied)
                        self.run["target_update_pending"] = pending
                        metadata = copy.deepcopy(self.run.copy())
                    try:
                        self._write_run_json(self.run["id"], "run.json", metadata)
                        self.export_json(self.run["id"], save=True)
                    except OSError:
                        pass
                self.error = f"Target update {'interrupted' if interrupted else 'failed'}: {exc}. " + ("All four outputs are confirmed off." if self.stop_confirmed else "STOP NOT CONFIRMED.")
                self.event("error", self.error)
                raise RuntimeError(self.error) from exc
        return self.state()

    def _sample(self, valid=True, reached=None, snapshot=None):
        with self.log_lock:
            return self._sample_locked(valid, reached, snapshot)

    def _sample_locked(self, valid=True, reached=None, snapshot=None):
        if self._stopping and snapshot is None:
            return  # The stop transaction owns the final, pre-restoration sample.
        if not self.recording or self.run is None:
            self._retry_storage_locked()
            return
        item = dict(timestamp=snapshot["timestamp"] if snapshot else now(),
                    elapsed_s=snapshot["elapsed_s"] if snapshot else round(time.monotonic()-self.started_mono, 3),
                    mode=self.mode, valid=valid)
        item.update(control_mode=self.run.get("control_mode", "hold"), target_revision=self.run.get("target_revision", 0))
        item.update(operation=self.run.get("operation", "experiment"),
                    compressor_restart_remaining_s=self.supervisor.compressor_state()["remaining_s"])
        interlock = snapshot["interlock"] if snapshot else self.supervisor.snapshot(time.monotonic())
        item.update(timestamp_eastern=eastern_iso(item["timestamp"]), time_zone=DISPLAY_TIME_ZONE,
                    control_engine=self.run.get("control_engine", "legacy"),
                    control_algorithm=self.run.get("control_algorithm", "legacy-hysteresis-v1"),
                    sample_interval_s=round(item["elapsed_s"] - self.samples[-1]["elapsed_s"], 3) if self.samples else None)
        requested = self.run.get("requested_setpoints", self.run["setpoints"])
        transition = self._target_transition.snapshot()
        item.update(requested_temperature_target=requested[0], requested_humidity_target=requested[2],
                    target_transition_id=transition["id"], target_transition_phase=transition["phase"])
        for pair in ("temperature", "humidity"):
            offset = 0 if pair == "temperature" else 2
            sample_channels = snapshot["channels"] if snapshot else self.channels
            item[pair + "_valid"] = bool(valid and all(self._sensor_valid(channel) for channel in sample_channels[offset:offset + 2]))
            item[pair + "_phase"] = interlock[pair]["phase"]
            item[pair + "_buffer_s"] = interlock[pair]["remaining_s"]
            item[pair + "_enabled"] = self.run.get("enabled_pairs", {}).get(pair, True)
            item[pair + "_mean"] = interlock[pair]["mean_pv"] if valid else None
            item[pair + "_difference"] = interlock[pair]["sensor_difference"] if valid else None
            item[pair + "_difference_warning"] = interlock[pair]["difference_warning"] if valid else None
            item[pair + "_target"] = self.run["setpoints"][0 if pair == "temperature" else 2]
            item[pair + "_reached"] = (reached[pair] if reached is not None else interlock[pair]["reached"]) if valid else None
            diagnostics = interlock[pair].get("control", {})
            for field in CONTROL_DIAGNOSTICS:
                value = self.run.get("control_basis") if field == "feedback_basis" else diagnostics.get(field)
                item[f"{pair}_{field}"] = value if valid else None
        for i, c in enumerate(snapshot["channels"] if snapshot else self.channels, 1):
            item[f"sensor_valid{i}"] = bool(valid and self._sensor_valid(c))
            for key in ("pv", "sp", "output"):
                item[f"{key}{i}"] = c.get(key) if valid else None
            item[f"disabled{i}"] = c.get("output_disabled") if valid else None
            pair_name = "temperature" if i <= 2 else "humidity"
            item[f"commanded_on{i}"] = interlock[pair_name]["active_channel"] == i if valid else None
            item[f"reported_on{i}"] = (not c.get("output_disabled", True) and c.get("output", 0) > 0) if valid else None
            item[f"hy{i}"] = c.get("parameters", {}).get("hy") if valid else None
        with self.lock:
            self.samples.append(item)
            self.samples = self.samples[-1800:]
            self.run["samples"] += 1
            self.run["last_sample_at"] = item["timestamp"]
        if len(self._pending_samples) >= MAX_BUFFERED_SAMPLES:
            self._pending_samples.pop(0)
            self._lost_samples += 1
            self._storage_issue("loss", f"Recording buffer full: {self._lost_samples} samples could not be saved.")
        self._pending_samples.append((self.run["id"], item))
        if self._mist.active:
            return  # Real PV row stays in existing buffer; no disk inside dose.
        self._retry_storage_locked()
        self._storage_issue("recording")

    def _storage_issue(self, kind, message=None):
        previous = self.storage_warning
        if message:
            self._storage_issues[kind] = message
        else:
            self._storage_issues.pop(kind, None)
        self.storage_warning = " ".join(self._storage_issues.values()) or None
        if self.storage_warning != previous and self.storage_warning:
            self.event("warning", self.storage_warning)

    @staticmethod
    def _append_sample_batch(path, rows):
        text = io.StringIO(newline="")
        csv.DictWriter(text, CSV_FIELDS).writerows(rows)
        payload = text.getvalue().encode("utf-8")
        # Roll back a failed/partial append before retry so a transient flush or
        # fsync failure cannot duplicate the same rows in the exported table.
        with path.open("r+b", buffering=0) as stream:
            stream.seek(0, os.SEEK_END)
            offset = stream.tell()
            try:
                if stream.write(payload) != len(payload):
                    raise OSError("Incomplete CSV append")
                stream.flush()
                os.fsync(stream.fileno())
            except OSError:
                try:
                    stream.seek(offset)
                    stream.truncate()
                    stream.flush()
                except OSError as rollback:
                    raise UncertainCSVWrite("CSV append could not be rolled back; its rows remain buffered.", offset) from rollback
                raise

    def _flush_pending_samples_locked(self):
        while self._pending_samples:
            run_id = self._pending_samples[0][0]
            count = next((i for i, (key, _) in enumerate(self._pending_samples) if key != run_id), len(self._pending_samples))
            rows = [item for _, item in self._pending_samples[:count]]
            try:
                repair = self._csv_repair_offsets.get(run_id)
                if repair is not None:
                    with (self._run_directory(run_id) / "samples.csv").open("r+b", buffering=0) as stream:
                        stream.seek(0, os.SEEK_END)
                        if stream.tell() < repair:
                            raise OSError("CSV history is shorter than its last durable boundary")
                        stream.truncate(repair)
                        stream.flush()
                        os.fsync(stream.fileno())
                    self._csv_repair_offsets.pop(run_id, None)
                self._append_sample_batch(self._run_directory(run_id) / "samples.csv", rows)
            except UncertainCSVWrite as exc:
                self._csv_repair_offsets[run_id] = exc.safe_prefix_bytes
                with self.lock:
                    recovery = copy.deepcopy(self.run.copy()) if self.run is not None and self.run["id"] == run_id else None
                if recovery is not None and self._activate_recovery(run_id, recovery, csv_prefix_bytes=exc.safe_prefix_bytes):
                    self._metadata_dirty = True
                    continue
                self._storage_issue("csv", f"CSV recovery is pending; samples remain buffered in memory. {exc}")
                return
            except OSError as exc:
                with self.lock:
                    recovery = copy.deepcopy(self.run.copy()) if self.run is not None and self.run["id"] == run_id else None
                if recovery is not None and self._activate_recovery(run_id, recovery, csv_prefix_bytes=self._csv_repair_offsets.get(run_id)):
                    self._metadata_dirty = True
                    continue
                self._storage_issue("csv", f"Recording is buffered in memory. {exc}")
                return
            del self._pending_samples[:count]
            self._metadata_dirty = True
        self._storage_issue("csv")

    def _persist_run_metadata_locked(self):
        if self.run is None:
            return
        with self.lock:
            self.run.update(storage_buffered_samples=len(self._pending_samples), storage_lost_samples=self._lost_samples)
            pending = self.run.get("target_update_pending", {})
            metadata = copy.deepcopy(self.run.copy())
            commit = pending.get("status") == "hardware_applied" and not self._pending_samples
            if commit:
                metadata.pop("target_update_pending", None)
        try:
            self._write_run_json(metadata["id"], "run.json", metadata)
        except OSError as exc:
            self._metadata_dirty = True
            self._storage_issue("metadata", f"Recording details are pending save. {exc}")
            return
        with self.lock:
            if commit:
                if self.run.get("target_update_pending") is pending and pending.get("status") == "hardware_applied":
                    self.run.pop("target_update_pending", None)
            # A stop/restoration may have added metadata while the filesystem
            # write was in progress. Keep that newer state pending for retry.
            self._metadata_dirty = self.run != metadata
        self._storage_issue("metadata")

    def _retry_storage_locked(self):
        self._flush_pending_samples_locked()
        if self.run is not None and (self.recording or self._metadata_dirty):
            self._persist_run_metadata_locked()
        if self._export_pending and not self._pending_samples and not self._metadata_dirty:
            self._export_pending = False
            try:
                self.export_json(self.run["id"], save=True)
            except OSError as exc:
                self._export_pending = True
                self._storage_issue("export", f"Export is pending. Existing CSV data is preserved. {exc}")

    def ensure_run_saved(self, run_id):
        """Retry pending data before export; never quietly omit RAM samples."""
        with self.log_lock:
            self._retry_storage_locked()
            pending = sum(key == run_id for key, _ in self._pending_samples)
            if pending:
                raise OSError(f"{pending} samples are buffered in memory. Storage is unavailable; retry Export after recovery.")
            if self.run is not None and self.run["id"] == run_id and self._metadata_dirty:
                raise OSError("Recording details are pending save. Retry Export after storage recovers.")
            if self.run is not None and self.run["id"] == run_id and self._export_pending:
                raise OSError("JSON export is pending. Existing CSV data is preserved; retry after storage recovers.")

    def _finish(self, status):
        with self.log_lock:
            with self.lock:
                if not self.recording:
                    return
                self.recording = False
                self.run.update(ended_at=now(), status=status)
                self.run["ended_at_eastern"] = eastern_iso(self.run["ended_at"])
                metadata = copy.deepcopy(self.run.copy())
                self._metadata_dirty = True
                self._export_pending = True
            try:
                self._retry_storage_locked()
            except OSError as exc:
                self._storage_issue("export", f"Export is pending. Existing CSV data is preserved. {exc}")

    def stop_recording(self):
        raise ValueError("Use Stop & Save to end control and recording together")

    def _stop_device_locked(self, reason):
        self._target_transition.cancel()
        # Disable all outputs before restoration, logging or filesystem work.
        # Emergency stop never waits for the ordinary operations/log locks.
        try:
            self._invalidate_native_context('safe_off_or_fault')
            self._mist.cancel(reason)
        except Exception:
            logging.exception("Stop intent bookkeeping failed before the OFF writes")
        with self.lock:
            self._stopping += 1
        try:
            with self.write_gate:
                stopped = self._stop_hardware(reason)
                if stopped["confirmed"]:
                    try:self._mist.confirmed_global_stop(stopped["snapshot"]["channels"] if isinstance(stopped["snapshot"], dict) else self.channels)
                    except Exception as exc:self.error = f"Outputs OFF; edge records retained in memory: {exc}"
            # No filesystem work is performed while holding the hardware gate.
            # _stopping blocks poll/Start/connection changes during finalization.
            if stopped["confirmed"]:
                self._save_cooldowns()
                try:self._mist.flush()
                except Exception as exc:
                    self.error = f"Outputs OFF; output-edge recording remains buffered: {exc}"
            if stopped["snapshot"] is not None and self.recording:
                try:
                    self._sample(valid=stopped["sample_valid"], reached=stopped["reached"], snapshot=stopped["snapshot"])
                except OSError:
                    pass
            self._finish(reason if stopped["confirmed"] else reason + "_unconfirmed")
            if self.run is not None and self._metadata_dirty:
                with self.log_lock:
                    try:
                        self._retry_storage_locked()
                    except OSError as exc:
                        self._storage_issue("recording", f"Recording details are pending save. {exc}")
            if stopped["confirmed"]:
                self.event("warning", "All four output-disable flags confirmed.")
                if self.profile_restore_warning:
                    self.event("warning", self.profile_restore_warning)
            else:
                self.error = "STOP NOT CONFIRMED. Check the device and use the physical emergency stop or isolate actuator power."
                self.event("error", self.error)
            return stopped["confirmed"]
        finally:
            with self.lock:
                self._stopping -= 1

    def _stop_hardware(self, reason):
        results = []
        self.stop_confirmed = False
        terminal_reached = dict(temperature=False, humidity=False)
        try:
            terminal = self.supervisor.snapshot(time.monotonic())
            terminal_reached = {pair: terminal[pair]["reached"] for pair in ("temperature", "humidity")}
            if self.recording and self.run is not None:
                with self.lock:
                    self.run.update(reached_pairs=terminal_reached, completed_before_stop=terminal["completed"])
            self.supervisor.reset()
        except Exception:
            logging.exception("Stop bookkeeping failed before the OFF writes")
        if self.controller is not None and self.connected:
            for i in range(1, 5):
                try:
                    self.controller.set_output_disabled(i, True)
                    results.append(dict(channel=i, confirmed=False, write_acknowledged=True))
                except Exception as exc:
                    results.append(dict(channel=i, confirmed=False, write_acknowledged=False, error=str(exc)))
            try:
                self._accept(self.controller.read_snapshot())
                for result, channel in zip(results, self.channels):
                    result["confirmed"] = bool(channel["output_disabled"])
                self.stop_confirmed = all(r["confirmed"] for r in results)
            except Exception as exc:
                for result in results:
                    result["error"] = result.get("error", "") + f" Readback failed: {exc}"
        else:
            results = [dict(channel=i, confirmed=False, error="Device not connected") for i in range(1, 5)]
        self.stop_results = results
        if self.stop_confirmed:
            self.supervisor.quiesce(self.channels, time.monotonic())
            self.control_owned = False
            self.idle_safe_monitor = True
        elif self.connected:
            # Keep responsibility for this device when an idle/manual shutdown
            # fails too. Do not permit switching away from unconfirmed outputs.
            self.control_owned = True
        record = self._preparing_run or self.run
        sensor_engine = record.get("control_engine", "legacy") if record else "legacy"
        sensor_targets = record.get("setpoints") if record else None
        sensors_valid = all(self._sensor_valid(self.channels[index]) for index in self._health_indices(sensor_targets, sensor_engine))
        # Freeze the final experiment sample BEFORE restoration changes SP/HY.
        # Persist it later without holding the hardware gate or poll races.
        snapshot = dict(timestamp=now(), elapsed_s=round(time.monotonic() - self.started_mono, 3),
                        channels=copy.deepcopy(self.channels), interlock=self.supervisor.snapshot(time.monotonic())) if self.recording else None
        if reason not in ("startup_safe_off", "reconnected_safe_off") and record and record.get("hardware_profile", {}).get("restore_on_stop"):
            self._restore_profile_hardware(record)
        return dict(confirmed=self.stop_confirmed, snapshot=snapshot,
                    sample_valid=self.stop_confirmed and sensors_valid, reached=terminal_reached)

    def _restore_profile_hardware(self, record):
        """Off-only, bounded restoration under write_gate; never writes files.

        The restoration policy and original HY were saved before the first
        profile write. Its result is metadata only; failure must not masquerade
        as a failed four-output stop. Actual newly-enabled readback does revoke
        stop confirmation, because that is a separate output-state failure.
        """
        profile = record["hardware_profile"]
        pending = record.get("target_update_pending", {}).get("hardware_profile")
        original = profile["original_hysteresis"]
        # Only the commit under write_gate replaces the accepted profile. A
        # pending record may describe half a pair, even if its intent is durable.
        # Keep it for diagnosis but never promote it as a side effect of Stop.
        restore_sp = list(profile["restore_setpoints"])
        controller = self.controller
        results = [dict(channel=i + 1, hysteresis=original[i], setpoint=restore_sp[i],
                        hy_restored=False, sp_restored=False) for i in range(4)]
        restoration = dict(status="pending", requested_at=now(), channels=results,
                           output_disable_confirmed=bool(self.stop_confirmed),
                           policy="original_hy_and_last_accepted_logical_sp")

        def save_result(status, message=None):
            restoration.update(status=status, completed_at=now(), warning=message)
            with self.lock:
                profile["restoration"] = copy.deepcopy(restoration)
                if isinstance(pending, dict):
                    pending["restoration"] = copy.deepcopy(restoration)
                record["profile_restoration"] = copy.deepcopy(restoration)
                if record is self.run:
                    self._metadata_dirty = True
                self.profile_restore_warning = message

        if not self.stop_confirmed or controller is None or not self.connected:
            save_result("skipped", "Controller settings were not restored because all four outputs are not confirmed off.")
            return

        known_profiles = [profile] + ([pending] if isinstance(pending, dict) else [])
        before = record.get("parameters_before", [])

        def read_safe():
            if self.controller is not controller:
                raise RuntimeError("The connected controller changed during restoration")
            controller.read_parameters()
            channels = controller.read_snapshot()
            self._accept(channels)
            with self.lock:
                # Persist the same null-normalized sensor telemetry exposed to
                # the UI, including when an unused input is unavailable.
                channels = copy.deepcopy(self.channels)
            if any(not channel["output_disabled"] for channel in channels):
                self.stop_confirmed = False
                self.control_owned = True
                self.idle_safe_monitor = False
                self.stop_results = [dict(channel=c["id"], confirmed=bool(c["output_disabled"]),
                                          error="Output state changed during profile restoration") for c in channels]
                raise RuntimeError("Output-disable confirmation changed during restoration")
            if device_identity(channels, self.mode, self.address) != profile["identity"]:
                raise RuntimeError("Unrelated controller parameters changed; restoration will not overwrite them")
            return channels

        def known_value(value, candidates):
            return isinstance(value, (int, float)) and any(isinstance(candidate, (int, float)) and abs(value - candidate) < 1e-8 for candidate in candidates)

        def restore_pair(offset):
                current = read_safe()
                for index in (offset, offset + 1):
                    allowed_hy = [original[index]]
                    allowed_sp = [restore_sp[index]]
                    if len(before) == 4:
                        allowed_sp.append(before[index].get("sp"))
                    for known in known_profiles:
                        allowed_hy += [known["hysteresis"][index], known["previous_hysteresis"][index]]
                        allowed_sp.append(known["operating_setpoints"][index])
                        allowed_sp.append(known.get("retained_setpoints", [None] * 4)[index])
                    if not known_value(current[index].get("parameters", {}).get("hy"), allowed_hy):
                        raise RuntimeError(f"CH{index + 1} HY changed externally; it was not overwritten")
                    if not known_value(current[index].get("sp"), allowed_sp):
                        raise RuntimeError(f"CH{index + 1} SP changed externally; it was not overwritten")
                for index in (offset, offset + 1):
                    result = results[index]
                    if abs(current[index]["parameters"]["hy"] - original[index]) > 1e-8:
                        controller.set_hysteresis(index + 1, original[index])
                    result["hy_restored"] = True
                    if abs(current[index]["sp"] - restore_sp[index]) > 1e-8:
                        # SP writes cannot enable outputs; still recheck the
                        # complete off state immediately before each write.
                        fresh = controller.read_snapshot()
                        if any(not channel["output_disabled"] for channel in fresh):
                            read_safe()  # Updates the truthful stop status.
                        controller.set_setpoint(index + 1, restore_sp[index])
                    result["sp_restored"] = True
                    result.pop("error", None)

        for offset in (0, 2):
            for attempt in range(2):
                try:
                    restore_pair(offset)
                    break
                except Exception as exc:
                    for index in (offset, offset + 1):
                        results[index]["error"] = str(exc)
                    # Stop deliberately suppresses the protocol's normal read
                    # retry. Once ALL outputs are confirmed off, one fresh
                    # reconciliation can finish a transiently interrupted
                    # restore. Never blindly replay an unacknowledged write:
                    # restore_pair rereads identity, off flags and actual values
                    # before writing only settings that still differ.
                    if not (attempt == 0 and self.stop_confirmed
                            and isinstance(exc, SerialResponseTimeout)):
                        break
                    restoration.setdefault("retries", []).append(
                        dict(channels=[offset + 1, offset + 2], error=str(exc)))
            if not self.stop_confirmed:
                break
        try:
            try:
                channels = read_safe()
            except SerialResponseTimeout:
                if not self.stop_confirmed:
                    raise
                channels = read_safe()
            for index, channel in enumerate(channels):
                results[index]["hy_restored"] = abs(channel["parameters"]["hy"] - original[index]) < 1e-8
                results[index]["sp_restored"] = abs(channel["sp"] - restore_sp[index]) < 1e-8
            restoration["readback"] = copy.deepcopy(channels)
            verified = all(row["hy_restored"] and row["sp_restored"] for row in results)
            if verified:
                save_result("restored")
                return
        except Exception as exc:
            restoration["readback_error"] = str(exc)
        save_result("partial", "Outputs were stopped, but original controller settings could not be fully restored. Check the profile before using the previous app.")

    def latch_stop(self, emergency=True):
        """Capture the user's stop intent before a worker waits for device I/O."""
        self.emergency.set()  # Stop inhibits ENABLE before cancelling the planner.
        self._target_transition.cancel()
        self.emergency.set()  # Never wait for deadline/journal state before inhibiting ENABLE.
        self._invalidate_native_context('stop_intent')
        self._mist.cancel("user_stop")
        with self.lock:
            self.stop_intent_revision += 1
            self._native_ledger.set_intent(target_revision=(self.run or {}).get('target_revision',0),
                stop_revision=self.stop_intent_revision,stopped=True)
            if emergency or self.stop_requested_reason != "emergency_stopped":
                self.stop_requested_reason = "emergency_stopped" if emergency else "stopped"
            self.emergency.set()

    def stop(self, emergency=True):
        # Latch before waiting for any active serial operation; Start/enable checks it per channel.
        with self.lock:
            self.pending_stops += 1
            try:
                self.latch_stop(emergency)
            except Exception:
                self.emergency.set()
                self.stop_requested_reason = self.stop_requested_reason or ("emergency_stopped" if emergency else "stopped")
                logging.exception("Stop latch bookkeeping failed before the OFF writes")
            self.stop_confirmed = False
        try:
            with self.stop_gate:
                self._stop_device_locked(self.stop_requested_reason)
            self.event("warning", "Stop All request processed" if emergency else "Stop & Save request processed")
        finally:
            with self.lock:
                self.pending_stops -= 1
        return self.state()

    def reset_emergency(self):
        with self.operations:
            with self.lock:
                if self.pending_stops or self._stopping:
                    raise ValueError("Stop is still pending. Reset is blocked.")
                if self.recording:
                    raise ValueError("Cannot reset the stop lock during a run")
                if self.control_owned or (self.connected and not self.stop_confirmed):
                    raise ValueError("Confirm all four outputs are disabled before resetting the stop lock")
                self.emergency.clear()
                self.stop_requested_reason = None
                self.error = None
            self.event("warning", "Stop lock reset. Outputs remain disabled until Start; any remaining off interval is preserved.")
        return self.state()

    def override_stop_lock(self, *, expected_stop_intent_revision=None):
        """Explicit operator recovery: fresh safe readback, never an enable."""
        with self.operations:
            with self.lock:
                if expected_stop_intent_revision is not None and (
                        type(expected_stop_intent_revision) is not int
                        or expected_stop_intent_revision != self.stop_intent_revision):
                    raise ValueError("A newer stop request superseded this override")
                if self.pending_stops or self._stopping or self.recording:
                    raise ValueError("Stop the run and wait for shutdown before overriding the lock")
                if not self.connected or self.controller is None:
                    raise ValueError("Reconnect the controller before overriding the lock")
                intent = self.stop_intent_revision
            with self.write_gate:
                try:
                    self._accept(self.controller.read_snapshot())
                    if not all(c["output_disabled"] for c in self.channels):
                        raise ValueError("All four outputs must be confirmed off before overriding the lock")
                except Exception:
                    self.readback_verified = False
                    self.stop_confirmed = False
                    raise
                with self.lock:
                    if self.pending_stops or self.stop_intent_revision != intent:
                        raise ValueError("A newer stop request superseded this override")
                    self.supervisor.quiesce(self.channels, time.monotonic())
                    self.supervisor.reset()
                    self.stop_confirmed = self.readback_verified = self.idle_safe_monitor = True
                    self.connection_lost = False
                    self.stop_results = [dict(channel=i, confirmed=True) for i in range(1, 5)]
                    self.control_owned = False
                    self.emergency.clear()
                    self.stop_requested_reason = None
                    self.error = None
            self.event("warning", "Stop lock overridden after fresh four-channel off readback. Press Start to begin a new run.")
        return self.state()

    def enable_outputs(self):
        raise ValueError("Direct output enabling is blocked. Use Start with interlocks")

    def _write_control_update_result(self, result):
        self.control_update_result = copy.deepcopy(result)
        try:
            dump_json(self.data_dir / "control-update-result.json", result)
        except OSError as exc:
            # The committed feedback state is not rolled back because an
            # acknowledgement file is unavailable. The durable intent remains.
            self.event("warning", f"Control update result could not be saved: {exc}")

    def _check_control_update(self):
        """Called only at a serialized poll boundary; never touches hardware.

        Stage both controllers before any mutation, save intent before commit,
        then switch all retained device feedback objects together. Stop remains
        independent: it can run during disk I/O and supersede the update.
        """
        request_path = self.data_dir / "control-update.json"
        request_id, request, module = None, None, None
        try:
            try:
                stat = request_path.stat()
            except FileNotFoundError:
                return
            signature = (stat.st_mtime_ns, stat.st_size)
            if signature == self._control_update_signature:
                return
            self._control_update_signature = signature
            if stat.st_size > 8192:
                raise ControlUpdateError("Control update request is too large")
            request = read_json(request_path)
            request_id = request.get("request_id") if isinstance(request, dict) else None
            if isinstance(request_id, str) and request_id in self._control_update_seen:
                return
            if isinstance(request_id, str):
                self._control_update_seen.add(request_id)
            stop_revision = self.stop_intent_revision
            was_emergency = self.emergency.is_set()
            run = self.run
            native_epoch=(self._native_context.session_id,self._native_context.revision,
                self._native_ledger.stop_revision,self._native_ledger.target_revision,
                self._mist.admission_generation)
            module = load_candidate(request, self.data_dir)
            source_stages=stage_all_sources(self,module,request['sha256'])
            replacements=[(s.pair,s.expected_control,s.replacement) for s in source_stages]
            validate_staged_controllers(self.supervisor, replacements, self.channels,
                                        time.monotonic(), module.ALGORITHM_VERSION)
            timestamp = now()
            record = dict(request_id=request["request_id"], status="prepared", schema=1, state_schema=1,
                algorithm_version=module.ALGORITHM_VERSION, previous_algorithm=self.active_control_algorithm,
                sha256=request["sha256"].lower(), module_path=str(Path(request["module_path"]).resolve()),
                timestamp=timestamp, timestamp_eastern=eastern_iso(timestamp), time_zone=DISPLAY_TIME_ZONE,
                elapsed_s=round(time.monotonic() - self.started_mono, 3) if self.recording else None,
                run_id=run["id"] if self.recording and run else None)
            uses_feedback = bool(self.recording and run and run.get("control_engine") != "legacy"
                                 and run.get("operation", "experiment") == "experiment")
            record["scope"] = "active_feedback" if uses_feedback else "future_starts"
            # Dedicated journal also covers idle updates and rejection during
            # the later stop-intent check. No disk work holds the hardware gate.
            dump_json(self.data_dir / "control-update-journal.json", record)
            with self.log_lock:
                if self.recording and run is self.run:
                    with self.lock:
                        staged_metadata = copy.deepcopy(run)
                    staged_metadata.setdefault("algorithm_history", []).append(copy.deepcopy(record))
                    staged_metadata["algorithm_update_pending"] = copy.deepcopy(record)
                    self._write_run_json(run["id"], "run.json", staged_metadata)
                with self.write_gate:
                    with self.lock:
                        if (self._stopping or self.pending_stops or self.stop_intent_revision != stop_revision
                                or self.emergency.is_set() != was_emergency or self.run is not run
                                or native_epoch!=(self._native_context.session_id,self._native_context.revision,
                                    self._native_ledger.stop_revision,self._native_ledger.target_revision,
                                    self._mist.admission_generation)
                                or any(pair.control is not old for pair, old, _ in replacements)):
                            raise ControlUpdateError("A concurrent stop or session change superseded this update")
                        validate_all_sources(self,source_stages)
                        try:record['native_source_receipts']=commit_all_sources(self,source_stages)
                        except BaseException:
                            self._stop_device_locked('native_source_integrity_fault')
                            raise
                        interlock_module.SoftwarePairController = module.SoftwarePairController
                        self.active_control_algorithm = module.ALGORITHM_VERSION
                        self.active_control_sha256 = request["sha256"].lower()
                        record["status"] = "applied"
                        if self.recording and run is self.run:
                            run.setdefault("algorithm_history", []).append(copy.deepcopy(record))
                            run.pop("algorithm_update_pending", None)
                            if uses_feedback:
                                run["control_algorithm"] = module.ALGORITHM_VERSION
                            self._metadata_dirty = True
                # Failure here cannot revoke the in-memory commit. The prepared
                # history was durable first; the ordinary metadata retry owns it.
                if self.recording and run is self.run:
                    self._persist_run_metadata_locked()
            result = dict(record, ok=True, recording=self.recording,
                          result_path=str((self.data_dir / "control-update-result.json").resolve()))
            self._write_control_update_result(result)
            self.event("info", f"Control algorithm updated to {module.ALGORITHM_VERSION}; targets, outputs and timing history retained.")
        except BaseException as exc:
            # Invalid local update code must never become a sampling fault that
            # stops an otherwise healthy experiment. Existing controllers remain
            # installed unless the atomic commit was already completed.
            if module is not None and interlock_module.SoftwarePairController is module.SoftwarePairController:
                self.event("warning", f"Control update applied; its acknowledgement is pending: {exc}")
                self._write_control_update_result(dict(request_id=request_id, ok=True, status="applied",
                    algorithm_version=self.active_control_algorithm, warning=str(exc), timestamp=now()))
                return
            if module is not None:
                sys.modules.pop(module.__name__, None)
            message = f"Control update rejected; current experiment continues: {exc}"
            self.event("warning", message)
            self._write_control_update_result(dict(request_id=request_id, ok=False, status="rejected",
                algorithm_version=self.active_control_algorithm, error=str(exc), timestamp=now(),
                result_path=str((self.data_dir / "control-update-result.json").resolve())))

    def poll_once(self, regular=True):
        # Service physical OFF before operations/model/command/file work. User
        # Stop retains its independent latch and shares this one hardware gate.
        pending_snapshot = None
        try:
            if self._mist.active:
                with self.write_gate:
                    dose=self._mist.deadline.dose
                    if regular and self._mist.timed_long and self._mist.regular_feedback_admitted():
                        pending_snapshot=self._mist.read_for_regular_timed()
                    elif regular and dose is not None and dose["first_power"] is None and not self._mist.deadline.off_required:
                        pending_snapshot=self._mist.read_for_regular_pending()
                    else:self._mist.service()
                if self._mist.active and pending_snapshot is None:return
        except Exception as exc:
            self.emergency.set()
            self._stop_device_locked("mist_deadline_fault")
            self.error = f"Mist deadline/recording fault: {exc}"
            return
        if not self.operations.acquire(blocking=False):
            return
        try:
            if self._stopping or not self.connected or not self.controller:
                return
            # Ordinary storage is serialized by operations, never by the I/O
            # gate. No concurrent poll can ENABLE behind a blocked disk write;
            # urgent OFF continues to bypass operations and use write_gate.
            self._mist.flush()
            if not regular:return
            if not self._mist.active:
                self._native_qualification.poll()
                self._check_control_update()
                self.target_commands.poll(self)
            self._mist.deliver_timing_receipts()  # Owning normal path, never hardware gate/Stop worker.
            snapshot_received = False
            try:
                self._native_refresh.service(self)
                if self.control_owned and not self.emergency.is_set():
                    with self.write_gate:
                        self._mist.begin_tick()
                        source=OneReadback(self.controller,pending_snapshot) if pending_snapshot is not None else self.controller
                        channels=self.supervisor.tick(source, time.monotonic())
                        # A nonpreemptible read/control turn may consume its
                        # allowance. Service due OFF before sample/file work.
                        if self._mist.active and self._mist.off_due():
                            self._mist.service()
                            channels=self._mist.last_channels
                        self._accept(channels)
                else:
                    self._accept(self.controller.read_snapshot())
                snapshot_received = True
                if self.recording and self.control_owned and not self.emergency.is_set() and not self._mist.active:
                    self._transition_service()
                if (self.recording and self.run and self.run.get("operation") == "cooling"
                        and self.supervisor.snapshot()["completed"]):
                    reason = self.supervisor.cooling_end_reason or "cooling_complete"
                    with self.stop_gate:
                        self._stop_device_locked(reason)
                    self.event("info", "Standalone cooling finished. Compressor is off; restart protection is active.")
                    return
                if self.recording or self.control_owned:
                    self._sensors_healthy(self.run.get("setpoints") if self.run else None,
                                          self.run.get("control_engine", "legacy") if self.run else "legacy")
                if self.idle_safe_monitor and any(not c["output_disabled"] for c in self.channels):
                    raise RuntimeError("An idle output was enabled unexpectedly")
                if (self.emergency.is_set() and self.control_owned and not self.stop_confirmed
                        and not self.pending_stops and any(not c["output_disabled"] for c in self.channels)
                        and time.monotonic()-self._off_retry_at>=5.):
                    # OFF is idempotent. The existing fault path reissues it and
                    # never clears the Stop lock or enables anything.
                    self._off_retry_at=time.monotonic()
                    raise RuntimeError("An output remains enabled after an unconfirmed Stop; reissuing OFF")
                try:
                    self._sample()
                except OSError as exc:
                    self._storage_issue("recording", f"Recording could not be saved. {exc}")
                finally:
                    self._mist.last_regular_at=time.monotonic()
                if not self.emergency.is_set():
                    self.error = None
            except InterlockInterrupted:
                # A user Stop already owns the shutdown. Do not relabel that
                # run as a sampling fault or race its result with another stop.
                pass
            except Exception as exc:
                self._target_transition.cancel()
                self._invalidate_native_context('readback_or_control_uncertainty')
                cause, seen = exc, set()
                self.connection_lost = False
                while cause is not None and id(cause) not in seen:
                    seen.add(id(cause))
                    if isinstance(cause, SerialTransactionError) or (not snapshot_received and isinstance(cause, OSError)):
                        self.connection_lost = True
                        break
                    cause = cause.__cause__
                if self.connection_lost:
                    self.readback_verified = False
                detail = str(exc).rstrip(".")
                self.error = f"Sampling failed: {detail}."
                if self.recording and self.run is not None:
                    with self.lock:
                        self.run["error"] = self.error
                if self.recording or self.control_owned or self.idle_safe_monitor:
                    self.emergency.set()
                    confirmed = self._stop_device_locked("fault_stopped")
                    self.error = (f"Control stopped: {detail}. All four outputs are confirmed off."
                                  if confirmed else f"Control stopped: {detail}. STOP NOT CONFIRMED; check the controller.")
                else:
                    self.error += " Displayed readings may be stale."
                # Preserve the original serial exception chain after urgent
                # shutdown, instead of reducing it to a RuntimeError label.
                logging.exception("Controller polling failed")
                self.event("error", self.error)
        finally:
            if not self._mist.active:self.target_commands.publish_status(self)
            self.operations.release()

    def loop(self):
        regular_at = time.monotonic()+1.
        while not self.done.wait(self._mist.wait_s(regular_at)):
            self.poll_once(regular=time.monotonic() >= regular_at)
            if time.monotonic() >= regular_at and (not self._mist.active or self._mist.last_regular_at >= regular_at):
                regular_at = time.monotonic()+1.

    def close(self):
        self._invalidate_native_context('close', end_session=True)
        self.done.set()
        self.emergency.set()
        # Abort any in-flight Start/enable, including its preparing phase.
        if self.recording or self.control_owned:
            self.stop()
        with self.operations:
            if self.recording or self.control_owned:
                self._stop_device_locked("service_stopped")
            if self.controller:
                self.controller.close()
                self.controller = None
            self.connected = False

    def shutdown(self):
        if self.recording:
            raise ValueError("A run is active. Stop & Save before closing.")
        self.close()
        return dict(ok=True, message="Service closed")

    def run_path(self, run_id):
        if not re.fullmatch(r"[0-9]{8}-[0-9]{6}-[a-f0-9]{6}", run_id):
            raise ValueError("Invalid run ID")
        path = self._run_directory(run_id)
        if not (path / "run.json").exists():
            raise FileNotFoundError("Run not found")
        return path

    def export_json(self, run_id, save=False):
        self.ensure_run_saved(run_id)
        path = self.run_path(run_id)
        with self.log_lock:
            meta = read_json(path / "run.json")
            with (path / "samples.csv").open(encoding="utf-8-sig", newline="") as f:
                rows = list(csv.DictReader(f))
        for row in rows:
            row.setdefault("control_engine", meta.get("control_engine", "legacy"))
            row.setdefault("control_algorithm", meta.get("control_algorithm", "legacy-hysteresis-v1"))
            row.setdefault("timestamp_eastern", eastern_iso(row["timestamp"]))
            row.setdefault("time_zone", DISPLAY_TIME_ZONE)
            for key in CSV_FIELDS:
                if key in CSV_TEXT_FIELDS or key.endswith(("_phase", "_decision")):
                    if key in CSV_NULLABLE_DIAGNOSTIC_TEXT_FIELDS:
                        row[key] = row.get(key) or None
                    continue
                value = row.get(key)
                row[key] = None if not value else (value.lower() == "true" if key == "valid" or key.startswith(("disabled", "commanded_on", "reported_on", "sensor_valid")) or key.endswith(("_enabled", "_warning", "_reached", "_feedback_conflict", "_valid", "_authority_limited", "_identification_allowed", "_feedback_observed", "_authority_observed", "_integral_learning", "_load_following", "_budget_exhausted")) else int(value) if key == "target_revision" or key.endswith(("_feedback_channel", "_response_samples", "_progress_refills")) else float(value))
        result = dict(metadata=meta, samples=rows)
        if save:
            self._write_run_json(run_id, "export.json", result)
            self._storage_issue("export")
        return result


class Handler(BaseHTTPRequestHandler):
    server_version = "KCMControl/1.0"

    def log_message(self, *args):
        pass

    @property
    def app(self):
        return self.server.app

    def _host_ok(self):
        port = self.server.server_port
        return self.headers.get("Host", "") in (f"127.0.0.1:{port}", f"localhost:{port}")

    def send(self, code, data, content_type="application/json; charset=utf-8", download=None):
        if not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'")
        if download:
            self.send_header("Content-Disposition", f'attachment; filename="{download}"')
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        if not self._host_ok():
            return self.send(403, dict(error="Only localhost is allowed"))
        path = urlparse(self.path).path
        try:
            if path == "/api/state":
                return self.send(200, self.app.state())
            if path == "/api/ports":
                from serial.tools import list_ports
                return self.send(200, dict(ports=[dict(device=p.device, description=p.description) for p in list_ports.comports()]))
            match = re.fullmatch(r"/api/runs/([^/]+)/(csv|json)", path)
            if match:
                run_id, kind = match.groups()
                if kind == "csv":
                    return self.send(200, (self.app.run_path(run_id) / "samples.csv").read_bytes(), "text/csv; charset=utf-8", run_id + ".csv")
                return self.send(200, self.app.export_json(run_id), download=run_id+".json")
            static = {"/": ("index.html", "text/html; charset=utf-8"), "/index.html": ("index.html", "text/html; charset=utf-8"), "/app.js": ("app.js", "text/javascript; charset=utf-8"), "/style.css": ("style.css", "text/css; charset=utf-8")}
            static["/static/app.js"] = static["/app.js"]
            static["/static/style.css"] = static["/style.css"]
            if path in static:
                file, content_type = static[path]
                return self.send(200, (ROOT / "static" / file).read_bytes(), content_type)
            return self.send(404, dict(error="Not found"))
        except Exception as exc:
            return self.send(400, dict(error=str(exc)))

    def do_POST(self):
        if not self._host_ok():
            return self.send(403, dict(error="Only localhost is allowed"))
        origin = self.headers.get("Origin")
        if origin and origin not in (f"http://127.0.0.1:{self.server.server_port}", f"http://localhost:{self.server.server_port}"):
            return self.send(403, dict(error="Cross-origin commands are blocked"))
        if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
            return self.send(415, dict(error="JSON required"))
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 16384:
                raise ValueError("Invalid request size")
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict):
                raise ValueError("A JSON object is required")
            path = urlparse(self.path).path
            if path == "/api/shutdown":
                result = self.app.shutdown()
                self.send(200, result)
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
            routes = {"/api/connect": lambda: self.app.connect(body), "/api/disconnect": self.app.disconnect, "/api/start": lambda: self.app.start(body), "/api/stop-recording": self.app.stop_recording, "/api/stop": lambda: self.app.stop(False), "/api/emergency-stop": self.app.stop, "/api/reset-emergency": self.app.reset_emergency, "/api/enable-outputs": self.app.enable_outputs}
            if path not in routes:
                return self.send(404, dict(error="Not found"))
            return self.send(200, routes[path]())
        except Exception as exc:
            return self.send(400, dict(error=str(exc)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--data-dir", type=Path, default=ROOT.parent / "data" / "runs")
    args = parser.parse_args()
    app = Dashboard(args.data_dir)
    httpd = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    httpd.daemon_threads = True
    httpd.app = app
    worker = threading.Thread(target=app.loop, daemon=True)
    worker.start()
    print(f"KCM Control: http://127.0.0.1:{args.port} — SIMULATION; no serial port opened", flush=True)
    try:
        httpd.serve_forever(poll_interval=.3)
    except KeyboardInterrupt:
        pass
    finally:
        app.close()
        httpd.server_close()


if __name__ == "__main__":
    main()
