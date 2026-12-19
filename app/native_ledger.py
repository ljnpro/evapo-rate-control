"""Host-owned issued permission/observed-output ledger, independent of brains.

Observed MV integration is not contact sensing. Gaps are UNKNOWN and charged
conservatively. Engine changes cannot erase observations, issues or exposure.
"""
from dataclasses import dataclass
import math
import threading
import uuid


class NativeSafetyError(RuntimeError):
    """Native facts/authority failure; never an algorithm fallback trigger."""


@dataclass(frozen=True)
class ActualFrame:
    session_id: str
    sequence: int
    observed_at: float
    # id, PV, operatingSP, MV, disabled; no proposed/forecast output.
    channels: tuple
    target_revision: int
    stop_revision: int


@dataclass(frozen=True)
class IssuedPermission:
    permission_id: str
    sequence: int
    channel: int
    issued_at: float
    source: str
    nominal_s: float | None
    exposure_upper_s: float | None
    gain_upper: float
    token_binding: tuple
    mode: str = 'NORMAL'
    session_id: str = ''
    target_revision: int = 0
    execution_context: tuple = ()
    qualified_at_admission: bool = False
    source_sha256: str | None = None
    source_epoch: int = 0
    stop_revision: int = 0


class NativeLedger:
    def __init__(self, session_id=None):
        self._lock=threading.RLock()
        self.session_id=session_id or uuid.uuid4().hex
        self.sequence=0;self.frame=None;self.frames=[];self.intervals=[];self.gaps=[]
        self.outputs_uncertain=True
        self.issues=[];self.off_confirmations={};self.dispatched=set()
        self.issue_actual={};self.issue_possible={};self.issue_first_observed=set()
        self.pending_segments=[];self.pending_carry={};self.pending_carry_at=None
        self.issue_first_positive={}
        self.enable_returns={}
        self.completed_timing_receipts={}
        self.actual_positive_s=[0.,0.,0.,0.];self.possible_gap_s=[0.,0.,0.,0.]
        self.off_since={i:None for i in range(1,5)}
        self.stop_revision=0;self.target_revision=0;self.stop_latched=False
        self.inherited_pending_upper=None  # Unknown prior water is NOT zero.
        self.inherited_at=None
        self.initialized=False

    def adopt_native_history_bound(self, upper, now):
        """One native startup/checkpoint decision, never an engine callback."""
        with self._lock:
            if self.initialized or self.issues or not isinstance(upper,(int,float)) or not math.isfinite(upper) or upper<0.:
                raise NativeSafetyError('Initial native history must be explicitly bounded once')
            self.inherited_pending_upper=float(upper);self.inherited_at=float(now);self.initialized=True

    def invalidate_continuity(self, session_id):
        with self._lock:
            self.session_id=session_id or uuid.uuid4().hex
            self.sequence+=1;self.frame=None
            self.outputs_uncertain=True
            self.off_since={i:None for i in range(1,5)}
            # Lifetime counters/issues and pending bounds survive reconnect.

    def set_intent(self, *, target_revision, stop_revision, stopped):
        with self._lock:
            if stop_revision<self.stop_revision:raise NativeSafetyError('Stop clock went backwards')
            self.target_revision=int(target_revision);self.stop_revision=int(stop_revision)
            self.stop_latched=bool(stopped)

    def mark_uncertain(self):
        self.outputs_uncertain=True

    @staticmethod
    def _arrival_remainder(a,b,now):
        """Integral of the conditional90-delay/90-tail survival function."""
        if b<=a:return 0.
        edge=now-90.;mature_end=min(b,edge)
        delayed=max(0.,b-max(a,edge))
        escaped=(90.*math.exp((mature_end-edge)/90.)*(-math.expm1((a-mature_end)/90.))
            if mature_end>a else 0.)
        return delayed+escaped

    def _pending_piece(self,a,b,fraction,issue,kind):
        if b<=a or fraction<=0.:return
        key=issue.permission_id if issue is not None else None
        used=(self.issue_actual[key]+self.issue_possible[key]) if key is not None else 0.
        limit=issue.exposure_upper_s if issue is not None else None
        gain=issue.gain_upper if issue is not None else 16.
        supported=(b-a)*fraction if limit is None else min((b-a)*fraction,max(0.,limit-used))
        cut=a+supported/fraction
        for left,right,price in ((a,cut,gain),(cut,b,max(16.,gain))):
            if right<=left:continue
            row=(left,right,fraction,price,key,kind)
            if self.pending_segments and self.pending_segments[-1][1]==left and self.pending_segments[-1][2:]==row[2:]:
                old=self.pending_segments[-1];self.pending_segments[-1]=(old[0],right,*row[2:])
            else:self.pending_segments.append(row)

    def _prune_pending(self,now):
        if self.pending_carry_at is not None:
            factor=math.exp(-(now-self.pending_carry_at)/90.)
            self.pending_carry={key:value*factor for key,value in self.pending_carry.items()}
        cutoff=now-900.;retained=[]
        for a,b,p,g,key,kind in self.pending_segments:
            end=min(b,cutoff)
            if end>a:
                self.pending_carry[key]=self.pending_carry.get(key,0.)+g*p*self._arrival_remainder(a,end,now)
            if b>cutoff:retained.append((max(a,cutoff),b,p,g,key,kind))
        self.pending_segments=retained;self.pending_carry_at=now

    def pending_by_issue(self,now):
        """Remaining recorded-input bound, excluding unspent future reserves."""
        factor=(math.exp(-(now-self.pending_carry_at)/90.) if self.pending_carry_at is not None else 1.)
        rows={key:value*factor for key,value in self.pending_carry.items()}
        for a,b,p,g,key,kind in self.pending_segments:
            rows[key]=rows.get(key,0.)+g*p*self._arrival_remainder(a,b,now)
        return rows

    @staticmethod
    def _channels(channels):
        if not isinstance(channels,list) or len(channels)!=4:raise NativeSafetyError('Four native outputs required')
        result=[]
        for i,c in enumerate(channels,1):
            if c.get('id')!=i or type(c.get('output_disabled')) is not bool:raise NativeSafetyError('Unknown output identity')
            values=(c.get('sp'),c.get('output'))
            if any(isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v) for v in values):
                raise NativeSafetyError('Invalid required native observation')
            if not 0.<=c['output']<=100.:raise NativeSafetyError('Invalid native MV')
            pv=c.get('pv')
            pv=float(pv) if not isinstance(pv,bool) and isinstance(pv,(int,float)) and math.isfinite(pv) else None
            result.append((i,pv,float(c['sp']),float(c['output']),c['output_disabled']))
        return tuple(result)

    def observe(self,channels,now):
        with self._lock:
            rows=self._channels(channels);prior=self.frame
            if prior and now<prior.observed_at:raise NativeSafetyError('Observation clock went backwards')
            if prior and now>prior.observed_at:
                dt=now-prior.observed_at
                for i,row in enumerate(prior.channels):
                    fraction=0. if row[-1] else row[3]/100.
                    if dt<=3.:
                        self.intervals.append((prior.observed_at,now,i+1,fraction))
                        self.actual_positive_s[i]+=dt*fraction
                        priced=False
                        for issue in self.issues:
                            end=min(now,self.off_confirmations.get(issue.permission_id,now))
                            overlap=max(0.,end-max(prior.observed_at,issue.issued_at)) if (issue.channel==i+1
                                and issue.session_id==self.session_id and issue.permission_id in self.dispatched) else 0.
                            if i==3 and overlap>0. and fraction>0.:
                                self._pending_piece(max(prior.observed_at,issue.issued_at),end,fraction,issue,'actual');priced=True
                            self.issue_actual[issue.permission_id]+=overlap*fraction
                        if i==3 and fraction>0. and not priced:
                            self._pending_piece(prior.observed_at,now,fraction,None,'actual')
                    elif not row[-1] or any(p.channel==i+1 and p.permission_id in self.dispatched
                            and p.permission_id not in self.off_confirmations for p in self.issues):
                        self.gaps.append((prior.observed_at,now,i+1))
                        self.possible_gap_s[i]+=dt
                        priced=False
                        for issue in self.issues:
                            if (issue.channel==i+1 and issue.session_id==self.session_id
                                    and issue.permission_id in self.dispatched):
                                end=min(now,self.off_confirmations.get(issue.permission_id,now))
                                start=max(prior.observed_at,issue.issued_at)
                                if i==3 and end>start:self._pending_piece(start,end,1.,issue,'possible');priced=True
                                self.issue_possible[issue.permission_id]+=max(0.,end-start)
                        if i==3 and not priced:self._pending_piece(prior.observed_at,now,1.,None,'possible')
            # A permission may have switched ON after the previous OFF sample.
            # Keep this unobserved onset as possible exposure, never fake MV.
            first_seen_before=set(self.issue_first_observed)
            for issue in self.issues:
                if (issue.session_id==self.session_id and issue.permission_id in self.dispatched
                        and issue.permission_id not in self.issue_first_observed and now>=issue.issued_at):
                    dt=max(0.,now-issue.issued_at)
                    if dt and not (prior and now-prior.observed_at>3.):
                        self.gaps.append((issue.issued_at,now,issue.channel))
                        self.possible_gap_s[issue.channel-1]+=dt
                        if issue.channel==4:self._pending_piece(issue.issued_at,now,1.,issue,'possible')
                        self.issue_possible[issue.permission_id]+=dt
                    self.issue_first_observed.add(issue.permission_id)
            self.sequence+=1
            self.outputs_uncertain=False
            self.frame=ActualFrame(self.session_id,self.sequence,float(now),rows,self.target_revision,self.stop_revision)
            self.frames.append(self.frame)
            for row in rows:
                channel=row[0]
                if not row[-1] and row[3]>0.:
                    issue=self.dispatched_open_issue(channel)
                    if issue is not None and issue.permission_id not in self.issue_first_positive:
                        # A zero-MV FE after ENABLE does not prove the later
                        # zero->positive observation window had zero input.
                        # The first-FE gap was charged above; add only the
                        # later disjoint onset window, never invented MV.
                        if (prior is not None and prior.observed_at>=issue.issued_at
                                and (prior.channels[channel-1][-1] or prior.channels[channel-1][3]<=0.)
                                and now>prior.observed_at and now-prior.observed_at<=3.
                                and issue.permission_id in first_seen_before):
                            start=prior.observed_at
                            # Initial positive FE already paid issue->now.
                            if start>issue.issued_at:
                                self.gaps.append((start,now,channel))
                                self.possible_gap_s[channel-1]+=now-start
                                if channel==4:self._pending_piece(start,now,1.,issue,'possible')
                                self.issue_possible[issue.permission_id]+=now-start
                        self.issue_first_positive[issue.permission_id]=now
                if row[-1]:
                    if self.off_since[channel] is None:self.off_since[channel]=now
                    for issue in self.issues:
                        if (issue.channel==channel and issue.session_id==self.session_id
                                and issue.permission_id not in self.off_confirmations and now>=issue.issued_at):
                            self.off_confirmations[issue.permission_id]=now
                else:self.off_since[channel]=None
            # Rolling physical observations may prune; lifetime totals/issues do not.
            self.intervals=[r for r in self.intervals if r[1]>now-900.]
            self.gaps=[r for r in self.gaps if r[1]>now-900.]
            self.frames=[r for r in self.frames if r.observed_at>=now-900.]
            self._prune_pending(now)
            return self.frame

    def remaining_off(self,channel,now):
        since=self.off_since[channel]
        return float('inf') if since is None else max(0.,(300. if channel==1 else 10. if channel==3 else 5.)-(now-since))

    def rolling_exposure_upper(self,now,channel=4):
        if self.outputs_uncertain:return float('inf')
        actual=sum(max(0.,min(b,now)-max(a,now-900.))*p for a,b,c,p in self.intervals if c==channel)
        unknown=sum(max(0.,min(b,now)-max(a,now-900.)) for a,b,c in self.gaps if c==channel)
        future=0.
        for issue in self.issues:
            if issue.channel!=channel or issue.permission_id in self.off_confirmations:continue
            if issue.exposure_upper_s is None:return float('inf')
            used=self.issue_actual[issue.permission_id]+self.issue_possible[issue.permission_id]
            future+=max(0.,issue.exposure_upper_s-used)
        return actual+unknown+future

    def pending_positive_upper(self,now,*,include_open_future=True):
        if not self.initialized or self.outputs_uncertain:return float('inf')
        pending=self.inherited_pending_upper*math.exp(-max(0.,now-self.inherited_at-90.)/90.)
        pending+=sum(self.pending_by_issue(now).values())
        for issue in self.issues:
            if issue.channel!=4:continue
            end=self.off_confirmations.get(issue.permission_id)
            if end is None:
                if issue.session_id!=self.session_id:return float('inf')
                if issue.exposure_upper_s is None:return float('inf')
                used=self.issue_actual[issue.permission_id]+self.issue_possible[issue.permission_id]
                future_already_priced=(not include_open_future and issue.permission_id in self.dispatched
                    and self.frame is not None and not self.frame.channels[issue.channel-1][-1])
                pending+=0. if future_already_priced else issue.gain_upper*max(0.,issue.exposure_upper_s-used)
        return pending

    def issue(self,channel,now,*,source,nominal_s=None,exposure_upper_s=None,gain_upper=16.,token_binding=(),mode='NORMAL',execution_context=(),qualified_at_admission=False,source_sha256=None,source_epoch=0):
        with self._lock:
            if (channel not in self.off_since or not isinstance(gain_upper,(int,float))
                    or not math.isfinite(gain_upper) or gain_upper<=0.):
                raise NativeSafetyError('Invalid native permission bound')
            row=IssuedPermission(uuid.uuid4().hex,self.sequence,channel,float(now),str(source),
                nominal_s,exposure_upper_s,float(gain_upper),tuple(token_binding),mode,self.session_id,
                self.target_revision,tuple(execution_context),bool(qualified_at_admission),source_sha256,int(source_epoch),
                self.stop_revision)
            self.issues.append(row);self.off_since[channel]=None
            self.issue_actual[row.permission_id]=0.;self.issue_possible[row.permission_id]=0.
            return row

    def record_enabled(self,issue,at):
        """Successful transaction/readback return, not a separately exposed ACK."""
        with self._lock:
            if (issue.session_id!=self.session_id or issue.permission_id not in self.dispatched
                    or not math.isfinite(at) or at<issue.issued_at):
                raise NativeSafetyError('Unbound native enable return')
            self.enable_returns.setdefault(issue.permission_id,float(at))

    def record_timing_receipt(self,permission_id,receipt):
        """Native data-only natural-deadline receipt, before optional pure delivery."""
        with self._lock:
            issue=next((r for r in self.issues if r.permission_id==permission_id),None)
            if issue is None or permission_id in self.completed_timing_receipts:return False
            required=('enable_at','first_positive_at','requested_s','deadline_at','off_dispatch_at','confirmed_off_at')
            if (issue.session_id!=self.session_id or issue.mode not in ('SHORT','TIMED_LONG')
                    or permission_id not in self.off_confirmations or permission_id not in self.issue_first_positive
                    or not all(isinstance(receipt.get(k),(int,float)) and math.isfinite(receipt[k]) for k in required)
                    or receipt['requested_s']!=issue.nominal_s
                    or receipt['enable_at']!=self.enable_returns.get(permission_id)
                    or receipt['first_positive_at']<issue.issued_at
                    or receipt['deadline_at']+1e-9<receipt['first_positive_at']+issue.nominal_s
                    or receipt['off_dispatch_at']<receipt['deadline_at']
                    or receipt['confirmed_off_at']<self.off_confirmations[permission_id]
                    or tuple(receipt.get('context',()))!=issue.execution_context):return False
            self.completed_timing_receipts[permission_id]=tuple(sorted(receipt.items()))
            return True

    def claim_dispatch(self,issue):
        with self._lock:
            if (issue not in self.issues or issue.session_id!=self.session_id
                    or issue.permission_id in self.dispatched):raise NativeSafetyError('Permission cannot replay or cross a native handle')
            self.dispatched.add(issue.permission_id)

    def dispatched_open_issue(self,channel):
        return next((r for r in reversed(self.issues) if r.channel==channel
            and r.session_id==self.session_id
            and r.permission_id in self.dispatched and r.permission_id not in self.off_confirmations),None)

    def matches_admission_lease(self,lease,now):
        if self.outputs_uncertain or self.stop_latched or self.frame is None:return False
        issue=next((r for r in self.issues if r.permission_id==lease.issue_id),None)
        if (issue is None or issue not in self.issues or issue.permission_id not in self.dispatched
                or issue.permission_id in self.off_confirmations or issue.session_id!=self.session_id
                or issue.target_revision!=self.target_revision or issue.stop_revision!=self.stop_revision
                or lease.session_id!=issue.session_id or lease.target_revision!=issue.target_revision
                or lease.stop_revision!=issue.stop_revision or lease.mode!=issue.mode
                or not issue.source.endswith(':'+lease.provenance) or len(issue.token_binding)!=3
                or issue.token_binding[2]!=lease.profile_digest or issue.exposure_upper_s is None
                or lease.original_exposure_s!=issue.exposure_upper_s or now>=lease.expires_at):return False
        row=self.frame.channels[issue.channel-1]
        direction=1 if issue.channel in (2,4) else -1
        remaining=max(0.,issue.exposure_upper_s-self.issue_actual[issue.permission_id]-self.issue_possible[issue.permission_id])
        return bool(not row[-1] and direction==lease.direction and lease.remaining_exposure_s==remaining and remaining>0.)

    def active_identity(self,channel,now):
        issue=self.dispatched_open_issue(channel)
        reviewed=bool(issue and issue.source=='primary:reviewed-primary-policy')
        if issue is None or issue.nominal_s is None or issue.exposure_upper_s is None and not reviewed:
            raise NativeSafetyError('Actual active output lacks independently bounded latch identity')
        first=self.issue_first_positive.get(issue.permission_id)
        deadline=(first+issue.nominal_s if first is not None and issue.mode in ('SHORT','TIMED_LONG') else None)
        used=self.issue_actual[issue.permission_id]+self.issue_possible[issue.permission_id]
        # Zero means no independently paid future authority for fallback. The
        # original healthy source alone can continue its reviewed NORMAL path.
        remaining=0. if issue.exposure_upper_s is None else max(0.,issue.exposure_upper_s-used)
        return issue.mode,issue.nominal_s,deadline,remaining
