"""STAGED candidate: CH4-only short-dose ownership; no port or worker created."""
import json
import copy
import math
import os
from threading import RLock
from datetime import datetime, timezone
from mist_deadline import MistDeadline, OffUnconfirmed, Readback
from timebase import eastern_iso


class OneReadback:
    """Consume one already validated FE, then delegate subsequent transactions."""
    def __init__(self, controller, channels):self.controller=controller;self.channels=channels
    def read_snapshot(self, *args, **kwargs):
        if self.channels is not None:
            channels=self.channels;self.channels=None;return copy.deepcopy(channels)
        return self.controller.read_snapshot(*args, **kwargs)
    def __getattr__(self,name):return getattr(self.controller,name)


class MistHost:
    TIMED_CAPABILITY=dict(version="mist-bounded-v1",max_s=10.,observe_s=.1,
                          onset_reserve_s=.5,off_reserve_s=1.)

    def __init__(self, app):
        self.app = app
        self.deadline = MistDeadline(startup_timeout_s=15.)
        self.tick_revision = 0
        self.admission_generation = 0
        self.pending = []
        self.capacity = 65536
        self.quantum_s = .25
        self.record_fault = None
        self.uncertain_append = False
        self.repair_offsets = {}
        self.utc_anchor = datetime.now(timezone.utc).timestamp()
        self.mono_anchor = self.clock()
        self.last_channels = None
        self._journal_lock = RLock()
        self.last_regular_at = -math.inf
        self.deferred_audit = []
        self._timing_request = None
        self._timing_off = None
        self._timing_receipts = []
        self.timing_receipt_counts = dict(queued=0, accepted=0, queued_for_owner=0,
            native_recorded=0,rejected=0, stale=0, absent=0, dropped=0)
        self.regular_work_allowance_s=.5  # Admission target, never a hard execution bound.

    def clock(self):
        import time
        return time.monotonic()

    @property
    def active(self):
        return self.deadline.dose is not None or self.deadline.off_required

    @property
    def timed_long(self):
        return bool(self.deadline.dose and self.deadline.dose.get("mode")=="TIMED_LONG")

    def off_due(self):
        dose=self.deadline.dose
        return self.deadline.off_required or bool(dose and self.clock()>=(dose["deadline"] if dose["deadline"] is not None else dose["startup_end"]))

    def regular_feedback_admitted(self):
        dose=self.deadline.dose
        return bool(self.timed_long and not self.off_due() and
                    (dose["deadline"] is None or self.clock()+self.regular_work_allowance_s<dose["deadline"]))

    @staticmethod
    def _context(control,mode):
        old=(getattr(control,"mist_host_quantum_s",1.),getattr(control,"mist_host_startup_grace_s",5.))
        return old+("mist-bounded-v1",) if mode=="TIMED_LONG" else old

    @staticmethod
    def _source_brain(control):
        return (control.source_controller if getattr(control,'native_managed_facade',False) else control)

    def configure_controller(self, control):
        if control.kind == "humidity":
            # Explicit compiled-host capability. Older compiled hosts never set it.
            control.mist_host_quantum_s = self.quantum_s
            control.mist_host_startup_grace_s = 15.
            control.mist_host_timed_capability=dict(self.TIMED_CAPABILITY)

    def begin_tick(self):
        self.tick_revision = self.admission_generation
        for pair in self.app.supervisor.pairs:
            if pair.control is not None:self.configure_controller(pair.control)

    def before_enable(self, pair, channel, at):
        # Admission is one state transaction. No device/file I/O is inside it.
        with self.deadline._state_lock:
            return self._before_enable_locked(pair, channel, at)

    def _before_enable_locked(self, pair, channel, at):
        if self.timed_long and self.off_due():return False  # No new ENABLE may outrank due mist OFF.
        if channel != 4 or pair.control is None:return
        if self.tick_revision != self.admission_generation:
            return False  # A live Apply can revoke an old request without a fault.
        if len(self.pending) > self.capacity-256:
            raise OffUnconfirmed("Hard bounded output-edge memory capacity exhausted")
        seconds = pair.control.minimum_on_s(1)
        if isinstance(seconds, bool) or not isinstance(seconds, (float, int)) or not math.isfinite(seconds) or not self.quantum_s <= seconds <= 10.:
            raise ValueError("Mist policy dose is outside the explicit host capability")
        # Longer doses retain ordinary full feedback ticks; do not freeze other
        # actuators for a multi-second optional timer. Short-dose mode is explicit.
        requested_mode=getattr(pair.control,"mist_requested_execution_mode",None)
        timed_long=requested_mode=="TIMED_LONG"
        if timed_long and not 1.<=seconds<=self.TIMED_CAPABILITY["max_s"]:
            raise ValueError("TIMED_LONG duration does not match the advertised capability")
        if seconds < 1. or timed_long:
            mode="TIMED_LONG" if timed_long else "SHORT"
            if timed_long:pair.control.mist_observed_startup_window_s=None
            self._timing_off = None
            token = self.deadline.enable_attempt(at, float(seconds),mode=mode)
            self._timing_request = dict(control=pair.control, model=pair.control.response_model,
                source_brain=self._source_brain(pair.control),
                execution_mode=mode,
                token=token, admission_generation=self.admission_generation,
                run_id=self.app.run.get("id") if self.app.run else None,
                target_revision=self.app.run.get("target_revision") if self.app.run else None,
                target=pair.target, model_generation=pair.control.response_model.generation,
                requested_s=float(seconds), registered_at=at)
            owner=getattr(self.app,'_native_engines',{}).get(id(pair))
            issued=getattr(owner,'dispatch_issue',None)
            if issued is not None:self._timing_request['native_permission_id']=issued.permission_id
        else:
            self._timing_request = None

    def bind_enabled(self, pair, channel, at):
        """Latch request identity after the existing confirmed enable transition.

        Data only: no receiver, model computation, storage or extra device I/O.
        """
        if channel != 4:return
        with self.deadline._state_lock:
            request=self._timing_request
            control=pair.control
            if (request is None or request["control"] is not control
                    or request["token"]!=self.deadline.generation
                    or request["admission_generation"]!=self.admission_generation):
                self._timing_request=None
                return
            context=getattr(control,"mist_active_timing_context",None)
            planned=getattr(control,"mist_active_dose_s",None)
            if (context is None or planned is None
                    or abs(planned-request["requested_s"])>1e-8):
                self._timing_request=None
                return
            request.update(enable_at=control.last_transition,context=tuple(context))
            if request["execution_mode"]=="TIMED_LONG" and tuple(context)!=self._context(control,"TIMED_LONG"):
                self._timing_request=None
                return
            self._bridge_startup(control)

    def _bridge_startup(self,control):
        dose=self.deadline.dose
        if (not dose or dose.get("mode")!="TIMED_LONG" or dose["first_power"] is None
                or getattr(control,"mist_observed_startup_window_s",None) is not None):return
        control.mist_observed_startup_window_s=max(0.,dose["first_power"]-dose["last_nonpositive_at"])

    def native_startup_window(self,permission_id):
        """Read only real timing-coordinator data for one native permission."""
        with self.deadline._state_lock:
            request=self._timing_request;dose=self.deadline.dose
            if (request is not None and request.get('native_permission_id')==permission_id
                    and dose is not None and dose.get('mode')=='TIMED_LONG'
                    and dose.get('first_power') is not None):
                return max(0.,dose['first_power']-dose['last_nonpositive_at'])
            receipt=self.app._native_ledger.completed_timing_receipts.get(permission_id)
            return dict(receipt).get('startup_window_s') if receipt is not None else None

    def _timing_binding_current(self, request, *, completed=False):
        if self.app.emergency.is_set():return False  # Stop latches before waiting for metadata revocation.
        pair=self.app.supervisor.pairs[1]
        control=pair.control
        run=self.app.run
        if (request["control"] is not control or control is None
                or request.get('source_brain') is not self._source_brain(control)
                or request["model"] is not control.response_model
                or request["model_generation"]!=control.response_model.generation
                or request["admission_generation"]!=self.admission_generation
                or pair.target!=request["target"]
                or run is None or run.get("id")!=request["run_id"]
                or run.get("target_revision")!=request["target_revision"]
                or self._context(control,request.get("execution_mode","SHORT"))!=request.get("context")):
            return False
        if completed:
            receipt=request["receipt"]
            if control.direction!=0 or control.last_transition!=receipt["confirmed_off_at"]:return False
        return True

    def _snapshot_timing_dispatch(self):
        """Snapshot only; cancellation/identity is checked again on delivery."""
        with self.deadline._state_lock:
            request=self._timing_request
            dose=self.deadline.dose
            if (request is None or dose is None or self.deadline.off_required
                    or dose["token"]!=self.deadline.generation
                    or dose["token"]!=request["token"]
                    or dose["first_power"] is None or dose["deadline"] is None
                    or "enable_at" not in request or not self._timing_binding_current(request)):
                return None
            control=request["control"]
            first=getattr(control,"mist_power_started_at",None)
            planned=getattr(control,"mist_active_dose_s",None)
            mode=request.get("execution_mode","SHORT")
            valid=(0.<planned<1. if mode=="SHORT" else 1.<=planned<=self.TIMED_CAPABILITY["max_s"])
            if (first is None or planned!=request["requested_s"]
                    or not valid or request["enable_at"]>first):return None
            packet=dict(request)
            packet["receipt"]=dict(kind=("mist_bounded_deadline_completion" if mode=="TIMED_LONG" else "mist_deadline_completion"),context=request["context"],
                enable_at=request["enable_at"],first_positive_at=first,requested_s=planned,
                coordinator_first_positive_at=dose["first_power"],deadline_at=dose["deadline"],
                last_nonpositive_at=dose["last_nonpositive_at"],
                token=request["token"],admission_generation=request["admission_generation"],
                run_id=request["run_id"],target_revision=request["target_revision"],
                registered_at=request["registered_at"],off_dispatch_provenance="serialized_writer_call_entry_not_ACK")
            if mode=="TIMED_LONG":
                packet["receipt"].update(execution_mode=mode,capability_version="mist-bounded-v1",
                    startup_window_s=getattr(control,"mist_observed_startup_window_s",None))
            return packet

    def _queue_timing_receipt(self):
        """Called after physical OFF/transition: queue immutable data, not model work."""
        with self.deadline._state_lock:
            packet=self._timing_off
            self._timing_off=None
            self._timing_request=None
            if packet is None or not self._timing_binding_current(packet):return
            control=packet["control"]
            receipt=packet["receipt"]
            committed=control.last_transition
            if (control.direction!=0 or committed<receipt["readback_off_at"]
                    or committed<receipt["off_dispatch_at"]):return
            # This exact post-proof transition timestamp is the pure archive's
            # identity. Raw verified FE time remains separately auditable.
            receipt["confirmed_off_at"]=committed
            native_id=packet.get('native_permission_id')
            if native_id is not None and self.app._native_ledger.record_timing_receipt(native_id,receipt):
                self.timing_receipt_counts['native_recorded']+=1
            if len(self._timing_receipts)>=64:
                self._timing_receipts.pop(0)
                self.timing_receipt_counts["dropped"]+=1
            self._timing_receipts.append(packet)
            self.timing_receipt_counts["queued"]+=1
            self.deadline._event("timing_receipt_queued",committed,receipt=dict(receipt))

    def deliver_timing_receipts(self):
        """Owning normal poll only, outside write_gate; never replay transition.

        The optional pure receiver is a bounded data-only operation. The state
        lock linearizes its acceptance against admission revocation/Stop intent;
        no hardware/file gate, device I/O, fit, wait or worker callback is used.
        """
        while True:
            with self.deadline._state_lock:
                if not self._timing_receipts:return
                packet=self._timing_receipts.pop(0)
                if not self._timing_binding_current(packet,completed=True):
                    self.timing_receipt_counts["stale"]+=1
                    continue
                receiver=getattr(packet["control"],"receive_mist_timing_receipt",None)
                if not callable(receiver):
                    self.timing_receipt_counts["absent"]+=1
                    continue
                try:accepted=bool(receiver(dict(packet["receipt"])))
                except Exception:accepted=False  # Optional calibration never owns experiment safety.
                managed=getattr(packet['control'],'native_managed_facade',False)
                self.timing_receipt_counts[("queued_for_owner" if managed else "accepted") if accepted else "rejected"]+=1

    def observe(self, channels, at, *, early=False, transaction="snapshot"):
        if not self.active:return
        self.last_channels = channels
        c = channels[3]
        token = self.deadline.dose["token"] if self.deadline.dose else self.deadline.generation
        self.deadline.observe(token, Readback(at, c["output_disabled"], c["output"]))
        self.deadline._event(transaction+"_transaction_returned", at,
            ack_state="not_separately_exposed", readback_at=at)
        if early and not c["output_disabled"] and c["output"] > 0.:
            control = self.app.supervisor.pairs[1].control
            if control is not None:
                control.response_model.output_edge(at, 1, c["output"])
                if getattr(control, "mist_power_started_at", None) is None:
                    control.mist_power_started_at = at
                self._bridge_startup(control)
        self.capture()

    def revoke_admissions(self):
        """Revoke old unadmitted demands without changing an admitted dose."""
        with self.deadline._state_lock:
            self.admission_generation += 1

    def cancel(self, reason):
        # Called at intent time, before waiting for operations/write_gate.
        with self.deadline._state_lock:
            self.admission_generation += 1
            if self.active:self.deadline.invalidate(self.clock(), reason)
            else:self.deadline.generation += 1

    def capture(self):
        with self._journal_lock, self.deadline._state_lock:
            self._capture_locked()

    def _capture_locked(self):
        events = self.deadline.events
        segments = self.deadline.observed_segments
        count = len(events)+len(segments)
        if len(self.pending)+count > self.capacity:
            self.record_fault = "Bounded output-edge buffer is full"
            raise OffUnconfirmed(self.record_fault)
        run_id = self.app.run["id"] if self.app.run else None
        for item in events + [dict(event="observed_power_segment", at=b, start_mono=a,
                                   end_mono=b, observed_fraction=p) for a,b,p in segments]:
            stamp = datetime.fromtimestamp(self.utc_anchor+item["at"]-self.mono_anchor, timezone.utc).isoformat(timespec="milliseconds")
            self.pending.append(dict(item, timestamp=stamp, timestamp_eastern=eastern_iso(stamp),
                                     monotonic_s=item["at"], channel=4, run_id=run_id))
        self.deadline.drain_records()

    def flush(self):
        if not self._journal_lock.acquire(blocking=False):return False
        try:return self._flush_locked()
        finally:self._journal_lock.release()

    def _flush_locked(self):
        if self.active:return
        if self.uncertain_append:
            run_id=self.pending[0]["run_id"] if self.pending else None
            if run_id and self.app.run and self.app.run["id"]==run_id and self.app._activate_recovery(run_id,self.app.run):
                self.uncertain_append=False
            else:
                self.app._storage_issue("output_edges", "Output-edge append is uncertain; new edges remain buffered without replay")
                return False
        while self.pending:
            run_id = self.pending[0]["run_id"]
            batch = [x for x in self.pending if x["run_id"] == run_id]
            path = ((self.app._run_directory(run_id) if run_id else self.app.data_dir)/"output-edges.jsonl")
            payload = ("".join(json.dumps(x, ensure_ascii=False)+"\n" for x in batch)).encode("utf-8")
            try:
                with path.open("a+b", buffering=0) as stream:
                    stream.seek(0, os.SEEK_END); offset = stream.tell()
                    try:
                        if stream.write(payload) != len(payload):raise OSError("Partial output-edge append")
                        stream.flush(); os.fsync(stream.fileno())
                    except OSError:
                        try:stream.seek(offset);stream.truncate();stream.flush()
                        except OSError:
                            self.uncertain_append = True
                            self.repair_offsets[str(path)]=offset
                        raise
            except OSError as exc:
                self.record_fault = str(exc)
                # Reuse the application's verified CSV/history failover. This
                # candidate also copies the durable edge prefix on that switch.
                if run_id and self.app.run and self.app.run["id"] == run_id and self.app._activate_recovery(run_id, self.app.run):
                    self.uncertain_append=False
                    continue
                self.app._storage_issue("output_edges", f"Output edges remain buffered; experiment continues. {exc}")
                if self.app.run:self.app.run["output_edges_buffered"] = len(self.pending)
                return False
            self.pending = [x for x in self.pending if x["run_id"] != run_id]
        self.record_fault = None
        self.app._storage_issue("output_edges")
        if self.app.run:self.app.run["output_edges_buffered"] = 0
        if self.deferred_audit:
            try:
                with (self.app.data_dir/"audit.jsonl").open("a",encoding="utf-8") as stream:
                    stream.write("".join(json.dumps(x,ensure_ascii=False)+"\n" for x in self.deferred_audit))
                self.deferred_audit.clear()
            except OSError:
                pass  # Retain bounded audit messages; physical edge queue is separate.
        if self.deadline.events or self.deadline.observed_segments:
            self.capture()
            self.flush()
        return True

    def _native_edge_at(self,control,c,before):
        """Canonical input time: the FE this read returned, for the model edge and first-positive only.

        Exactly one new ledger frame since the read began, with the device's own receipt stamp and
        this MV. Deadlines and freshness keep the real clock. Anything else keeps the real clock too,
        and any resulting gap shows as missing input. No tolerance.
        """
        now=self.clock();ledger=getattr(self.app,'_native_ledger',None);frame=getattr(ledger,'frame',None)
        if frame is None or frame.session_id!=ledger.session_id or ledger.sequence!=before+1:return now
        row=frame.channels[3];last=getattr(control,'last_transition',None)
        if (row[-1] or row[3]!=c['output'] or not 0.<=now-frame.observed_at<=3.
                or frame.observed_at!=getattr(self.app.controller,'last_snapshot_received_at',frame.observed_at)
                or last is not None and frame.observed_at<last):return now
        return frame.observed_at

    def read_ch4(self):
        before=getattr(getattr(self.app,'_native_ledger',None),'sequence',None)
        channels = self.app.controller.read_snapshot(retry=False) if self.app.mode == "serial" else self.app.controller.read_snapshot()
        self.app.supervisor._healthy(channels)
        for pair in self.app.supervisor.pairs:self.app.supervisor._expected(channels, pair)
        self.last_channels = channels
        self.app._accept(channels)
        c = channels[3]
        pair=self.app.supervisor.pairs[1]
        if pair.target is not None and pair.control is not None:
            pv=(channels[3]["pv"] if self.app.supervisor.control_engine=="classic" else
                (channels[2]["pv"]+channels[3]["pv"])/2.)
            reached=(pv>=pair.target-pair.stop_band if self.app.supervisor.control_mode=="single" else
                     pv-pair.target>=pair.control.tuning.overshoot_limit)
            if reached:self.cancel("raw_mist_goal_guard")
        if not c["output_disabled"] and c["output"] > 0.:
            control = self.app.supervisor.pairs[1].control
            if control is not None:
                edge=self._native_edge_at(control,c,before)
                control.response_model.output_edge(edge, 1, c["output"])
                if getattr(control, "mist_power_started_at", None) is None:control.mist_power_started_at = edge
        return Readback(self.clock(), c["output_disabled"], c["output"])

    def disable_ch4(self):
        # Existing protocol supplies bounded lost-ACK reconciliation and full FE.
        packet=self._snapshot_timing_dispatch()
        dispatched=self.clock()  # Actual writer call entry, never inferred from return.
        if packet is not None:
            receipt=packet["receipt"]
            if (dispatched<receipt["deadline_at"]
                    or dispatched+1e-9<receipt["first_positive_at"]+receipt["requested_s"]):packet=None
            else:receipt["off_dispatch_at"]=dispatched
        self._timing_off=packet
        channels = self.app.controller.set_output_disabled(4, True)
        if channels is None:channels = self.app.controller.read_snapshot()
        self.app.supervisor._all_disabled(channels, (3, 4))
        self.app.supervisor._healthy(channels)
        self.last_channels = channels
        if self._timing_off is not None:self._timing_off["receipt"]["readback_off_at"]=self.clock()
        self.deadline._event("disable_transaction_returned", self.clock(),
            ack_state="not_separately_exposed", readback_at=self.clock())
        return Readback(self.clock(), channels[3]["output_disabled"], channels[3]["output"])

    def service(self):
        if not self.active:return "idle"
        action = self.deadline.service(self)
        control=self.app.supervisor.pairs[1].control
        if control is not None:self._bridge_startup(control)
        if action in ("observe","off_pending") and self.deadline.off_required:
            action=self.deadline.service(self)  # Bounded immediate OFF after bad/new raw observation.
        if action == "off" or (self.last_channels is not None and self.last_channels[3]["output_disabled"] and not self.active):
            self.app.supervisor.observe_outputs(self.last_channels)
            self.app.supervisor._record_off(self.app.supervisor.pairs[1], self.clock())
            self._queue_timing_receipt()
            self.app._accept(self.last_channels)
        self.capture()
        return action

    def read_for_regular_timed(self):
        """Reuse a validated FE for full feedback while a long deadline allows it."""
        if not self.regular_feedback_admitted():return None
        snapshot=self.read_ch4()
        dose=self.deadline.dose
        if dose is None:return None
        self.deadline.observe(dose["token"],snapshot)
        control=self.app.supervisor.pairs[1].control
        if control is not None:self._bridge_startup(control)
        self.capture()
        if self.off_due():
            self.service()
            return None
        # A transaction may itself consume the remaining work allowance.
        return self.last_channels if self.regular_feedback_admitted() else None

    def read_for_regular_pending(self):
        """Keep 1s feedback during zero-power startup without a duplicate FE."""
        snapshot=self.read_ch4()
        token=self.deadline.dose["token"]
        self.deadline.observe(token,snapshot)
        self.capture()
        if self.deadline.off_required:
            self.service()
            return None
        if not self.active:
            self.app.supervisor.observe_outputs(self.last_channels)
            self.app.supervisor._record_off(self.app.supervisor.pairs[1],self.clock())
            return self.last_channels
        if self.deadline.off_required or self.deadline.dose["first_power"] is not None:return None
        return self.last_channels

    def confirmed_global_stop(self, channels):
        if self.active and channels[3]["output_disabled"]:
            dose = self.deadline.dose
            token = dose["token"] if dose else self.deadline.generation
            self.deadline.observe(token, Readback(self.clock(), True, channels[3]["output"]))
            self.deadline._event("global_off_confirmed", self.clock())
            self.deadline.dose = None; self.deadline.off_required = False
            self.deadline.fault = None
            self.capture()

    def wait_s(self, regular_at):
        allow_regular=(self.timed_long and self.regular_feedback_admitted())
        due = self.deadline.next_wake(self.clock(), regular_at if not self.active or allow_regular else math.inf)
        return max(0., min(1., (due if due is not None else self.clock()+1.)-self.clock()))
