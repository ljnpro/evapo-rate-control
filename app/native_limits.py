"""Independent native engineering ceilings; never read a dirty primary brain.

No reduced response certificate is inferred from cf/quality booleans. This
minimal registry supplies explicit generic humidity bounds only. Thermal or
reduced ceilings require a separately reviewed native certificate provider.
"""
from dataclasses import dataclass
import math
from backup_control import DoseLimit,NativeAdmissionLease,finite
from native_ledger import NativeSafetyError

# Provisional engineering admission/coalescing policy, NOT a manufacturer or
# minimum-physical-run guarantee. Safety/normal goal OFF always wins.
DRY_SOFT_NOMINAL_MIN_S=30.


@dataclass(frozen=True)
class NativeScopeCertificate:
    """An explicit independently checked native bound, NOT a primary cf bit.

    The native qualification owner supplies this only after reviewing actual
    evidence. Registration verifies physical/request identity and scope, not a
    new statistical fit or physical-gain identification. No automatic import.
    """
    certificate_id:str
    evidence_id:str
    session_id:str
    profile_digest:str
    pair:str
    mode:str
    context:tuple
    minimum_s:float
    maximum_s:float
    input_upper_s:float
    response_upper_per_s:float
    temperature_range:tuple
    pv_range:tuple
    native_request_ids:tuple
    validated_at:float
    expires_at:float
    delay_upper_s:float=90.
    tau_upper_s:float=90.
    continuous:bool=False
    direction:int=1
    humidity_range:tuple|None=None
    startup_limit_s:float=0.
    timing_policy:str|None=None


class NativeCeilingRegistry:
    requires_attestation=False  # Generic service grants no prior/certificate authority.
    identity=()
    def __init__(self,ledger,*,authority=None,quantum_s=.25,timed_max_s=10.,startup_reserve_s=.5,off_reserve_s=1.):
        self.ledger=ledger
        self.authority=authority;self.certificates=()
        self.qualification_provider=None
        self.quantum_s=quantum_s;self.timed_max_s=timed_max_s
        self.startup_reserve_s=startup_reserve_s;self.off_reserve_s=off_reserve_s

    def register_native_certificate(self,certificate):
        """Native-only registration; engines receive immutable limits, not self.

        This is an attestation integration API. A structurally valid record is
        not a physical-quality PASS; the separate native qualifier owns that
        decision and must bind its evidence_id in the release/trial receipt.
        """
        c=certificate;l=self.ledger;a=self.authority
        nums=(c.minimum_s,c.maximum_s,c.input_upper_s,c.response_upper_per_s,c.validated_at,c.expires_at,
            c.delay_upper_s,c.tau_upper_s,c.startup_limit_s) if isinstance(c,NativeScopeCertificate) else ()
        if (not isinstance(c,NativeScopeCertificate) or not isinstance(c.certificate_id,str) or not c.certificate_id
                or len(c.certificate_id)>128 or not isinstance(c.evidence_id,str) or not c.evidence_id
                or c.session_id!=l.session_id or a is None or a.profile is None or c.profile_digest!=a.profile[1]
                or c.pair not in ('temperature','humidity') or c.mode not in ('SHORT','TIMED_LONG','NORMAL')
                or type(c.direction) is not int or c.direction not in (-1,1)
                or type(c.continuous) is not bool
                or c.timing_policy not in (None,'native-receipt-max8-v1')
                or c.timing_policy is not None and (c.pair!='humidity' or c.direction!=1 or c.mode=='NORMAL')
                or c.pair=='temperature' and c.direction<0
                or c.direction<0 and c.mode!='NORMAL'
                or c.mode=='SHORT' and not self.quantum_s<=c.minimum_s<=c.maximum_s<1.
                or c.mode in ('TIMED_LONG','NORMAL') and c.minimum_s<1.
                or c.mode=='TIMED_LONG' and c.maximum_s>self.timed_max_s
                or not isinstance(c.context,tuple) or not isinstance(c.native_request_ids,tuple)
                or not all(isinstance(key,str) and key for key in c.native_request_ids)
                or not nums or not all(finite(v) for v in nums) or not 0.<c.minimum_s<=c.maximum_s<=c.input_upper_s
                # MIST uses the existing native90/90 ledger. New directional
                # T/DRY pending uses its own explicitly evidenced family;
                # never silently import the faster humidity tail into heat.
                or c.response_upper_per_s<=0. or c.delay_upper_s<0. or c.tau_upper_s<=0.
                or c.pair=='humidity' and c.direction>0 and (c.delay_upper_s>90. or c.tau_upper_s>90.)
                or not 0.<=c.startup_limit_s<=15.
                or c.expires_at<=c.validated_at or c.continuous and c.mode!='NORMAL'
                or any(not isinstance(r,tuple) or len(r)!=2 or not all(finite(v) for v in r) or r[0]>r[1]
                    for r in (c.temperature_range,c.pv_range))
                or not c.native_request_ids or len(set(c.native_request_ids))!=len(c.native_request_ids)):
            raise NativeSafetyError('Missing independent native certificate scope/evidence')
        issues={r.permission_id:r for r in l.issues}
        for key in c.native_request_ids:
            r=issues.get(key)
            if (r is None or r.session_id!=c.session_id or r.mode!=c.mode or r.execution_context!=c.context
                    or r.target_revision!=l.target_revision or r.stop_revision!=l.stop_revision
                    or r.channel!=(2 if c.pair=='temperature' else 4 if c.direction>0 else 3) or not r.source_sha256
                    or not finite(r.nominal_s) or r.nominal_s<=0.
                    or key not in l.enable_returns or key not in l.issue_first_positive or key not in l.off_confirmations
                    or l.issue_actual.get(key,0.)<=0. or l.off_confirmations[key]>c.validated_at
                    or r.mode in ('SHORT','TIMED_LONG') and key not in l.completed_timing_receipts):
                raise NativeSafetyError('Certificate lacks exact actual native execution lineage')
        observed=[issues[key] for key in c.native_request_ids]
        if (c.minimum_s<min(r.nominal_s for r in observed if r.nominal_s is not None)
                or c.input_upper_s>max(l.issue_actual[r.permission_id]+l.issue_possible[r.permission_id] for r in observed)
                or c.startup_limit_s<max(l.issue_first_positive[r.permission_id]-r.issued_at for r in observed)):
            raise NativeSafetyError('Qualification declares unobserved request/exposure/startup support')
        self.certificates=tuple(x for x in self.certificates if x.certificate_id!=c.certificate_id)+(c,)
        self.requires_attestation=True;self.identity=tuple(x.certificate_id for x in self.certificates)

    def backup_scope_qualified(self,pair,now,feedback_interval_s=1.,*,target=None):
        # Generic16 is a conservative ceiling, not physical-quality evidence.
        limits=self._qualified(pair,now,feedback_interval_s)
        if not limits:return False
        if target is None:return bool(limits)  # Read-only scope inventory, not production activation.
        f=self.ledger.frame
        if f is None:return False
        ids=(1,2) if pair=='temperature' else (3,4)
        pv=(f.channels[ids[0]-1][1]+f.channels[ids[1]-1][1])/2.
        needed=1 if target>pv else -1 if target<pv else 0
        lease=self.active_admission(pair,now)
        return bool(lease is not None or any(v.direction==needed for v in limits))

    def needs_attestation(self,pair,now):
        p=self.qualification_provider;f=self.ledger.frame
        if p is None or f is None:return False
        for c in self.certificates:
            if c.pair==pair and p.context_valid(c,now) and finite(p.pending_upper(c,now)):
                return True
        return False

    def active_admission(self,pair,now):
        l=self.ledger;a=self.authority;f=l.frame;p=self.qualification_provider
        if f is None or l.outputs_uncertain or l.stop_latched or p is None or a is None or a.profile is None:return None
        for c in self.certificates:
            if c.pair!=pair or not p.context_valid(c,now):continue
            ch=(2 if pair=='temperature' else 4 if c.direction>0 else 3)
            r=l.dispatched_open_issue(ch)
            if (r is None or r.source.split(':',1)[-1]!='native:'+c.certificate_id
                    or r.exposure_upper_s is None or r.mode!=c.mode or r.execution_context!=c.context
                    or len(r.token_binding)!=3 or r.token_binding[2]!=c.profile_digest):continue
            expiry=min(c.expires_at,r.issued_at+c.startup_limit_s+r.exposure_upper_s)
            first=l.issue_first_positive.get(r.permission_id)
            if first is not None and r.mode in ('SHORT','TIMED_LONG'):
                expiry=min(expiry,first+r.nominal_s+self.off_reserve_s)
            remaining=max(0.,r.exposure_upper_s-l.issue_actual[r.permission_id]-l.issue_possible[r.permission_id])
            lease=NativeAdmissionLease('native-issued-admission-v1',r.permission_id,r.session_id,
                r.target_revision,r.stop_revision,c.profile_digest,c.direction,c.mode,'native:'+c.certificate_id,
                r.exposure_upper_s,remaining,expiry)
            if l.matches_admission_lease(lease,now):return lease
        return None

    def tail_bounds(self,provenance):
        c=next((c for c in self.certificates if provenance=='native:'+c.certificate_id),None)
        return (max(90.,c.delay_upper_s),max(90.,c.tau_upper_s)) if c else (90.,90.)

    def snapshot(self,*,pair,now,feedback_interval_s=1.):
        qualified=self._qualified(pair,now,feedback_interval_s)
        if pair!='humidity':return qualified  # No invented temperature/DRY kernel bound.
        # Engines add their FULL active future. Native commit independently
        # checks the total reservation-inclusive pool; do not charge it twice.
        pending=self.ledger.pending_positive_upper(now,include_open_future=False)
        if pending==float('inf'):return qualified
        remaining=max(0.,12.-self.ledger.rolling_exposure_upper(now))
        active=bool(self.ledger.frame and not self.ledger.frame.channels[3][-1])
        off=0. if active else self.ledger.remaining_off(4,now)
        common=dict(direction=1,response_upper_per_s=16.,pending_upper=pending,
            uncertainty=.25,deviation_limit=1.,remaining_exposure_s=remaining,
            off_remaining_s=off,provenance='generic',minimum_off_s=5.)
        reserve=self.off_reserve_s if active else self.startup_reserve_s+self.off_reserve_s
        result=[DoseLimit(mode='SHORT',minimum_s=self.quantum_s,maximum_s=.999999,
            reserve_s=reserve,**common)]
        if self.timed_max_s>=1.:
            result.append(DoseLimit(mode='TIMED_LONG',minimum_s=1.,maximum_s=self.timed_max_s,
                reserve_s=reserve,**common))
        # Ordinary continuous mode is not silently capped to timed_max. It has
        # its own next-feedback reserve and still requires full finite payment.
        result.append(DoseLimit(mode='NORMAL',minimum_s=1.,maximum_s=10.,
            reserve_s=(self.off_reserve_s if active else 2.*feedback_interval_s+self.off_reserve_s),
            continuous=True,**common))
        return tuple(qualified)+tuple(result)

    def _qualified(self,pair,now,feedback_interval_s):
        l=self.ledger;a=self.authority;f=l.frame
        if (f is None or l.outputs_uncertain or a is None or a.profile is None
                or not 0.<=now-f.observed_at<=3.):return ()
        ids=(1,2) if pair=='temperature' else (3,4)
        if any(f.channels[i-1][1] is None for i in ids+(1,2)):return ()
        pv=sum(f.channels[i-1][1] for i in ids)/2.;temperature=(f.channels[0][1]+f.channels[1][1])/2.
        result=[]
        lease=self.active_admission(pair,now)
        for c in self.certificates:
            if (c.pair!=pair or c.session_id!=l.session_id or c.profile_digest!=a.profile[1]
                    or not c.validated_at<=now<=c.expires_at
                    or not c.temperature_range[0]<=temperature<=c.temperature_range[1]
                    or not c.pv_range[0]<=pv<=c.pv_range[1]):continue
            provider=self.qualification_provider
            if provider is None or not provider.context_valid(c,now):continue
            if not 0.<=now-a.profile[0]<=3. and not (lease is not None and lease.provenance=='native:'+c.certificate_id):continue
            humidity=(f.channels[2][1]+f.channels[3][1])/2. if all(f.channels[i][1] is not None for i in (2,3)) else None
            if c.pair=='temperature' and (c.humidity_range is None or humidity is None
                    or not c.humidity_range[0]<=humidity<=c.humidity_range[1]):continue
            output_channel=ids[1] if c.direction>0 else ids[0]
            active=not f.channels[output_channel-1][-1]
            reserve=self.off_reserve_s if active else (2.*feedback_interval_s+self.off_reserve_s
                if c.mode=='NORMAL' else self.startup_reserve_s+self.off_reserve_s)
            if c.timing_policy is not None:
                reserve=provider.timing_reserve(c,now,active=active,fallback=reserve)
            # A continuous DRY scope owns its own NORMAL horizon. Engine and gate
            # price it once in full at the new issue; MIST and heat keep 10s.
            horizon=float('inf') if c.mode!='NORMAL' or c.continuous and c.direction<0 else 10.
            maximum=min(c.maximum_s,c.input_upper_s-reserve,horizon)
            minimum=(max(c.minimum_s,DRY_SOFT_NOMINAL_MIN_S)
                if c.pair=='humidity' and c.direction<0 and c.mode=='NORMAL' and not active else c.minimum_s)
            if maximum<minimum:continue
            pending=provider.pending_upper(c,now,include_open_future=False)
            if not finite(pending):continue
            result.append(DoseLimit(c.direction,c.mode,minimum,maximum,reserve,c.response_upper_per_s,pending,
                .25,.5 if pair=='temperature' else 1.,c.input_upper_s,0. if active else l.remaining_off(output_channel,now),c.continuous,
                'native:'+c.certificate_id,a.revision,10. if output_channel==3 else 5.))
        return tuple(result)
