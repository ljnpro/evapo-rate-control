"""Native engineering tracking qualification, not a response/tail certificate.

No family, gain, prior history, CF or NET is inferred here. Actual performance
may qualify this explicitly weaker feedback policy in a narrow current scope.
Automatic use ships OFF. A root-owned bounded trial can earn performance first.
"""
from collections import deque
from dataclasses import replace
from pathlib import Path
import json
import math
from backup_control import DoseLimit, NativeAdmissionLease, finite

SCHEMA='native-engineering-quality-v1'
IMPLEMENTATION_SHA256='A449F13B503D40D83EAC4D13310ABE6C36BB047C4803A74E14AF16D7532C9A80'  # Builder pins this component with this literal blanked.
DEPLOYMENT_ACCEPTANCE=None  # Set only after a real prospective root-controlled trial.
WINDOW_S=300.
MAX_GAP_S=5.
QUALITY={'temperature':(.8,1.,.5,.05),'humidity':(5.,6.,3.,.08)}
RESPONSE_FLOOR={'temperature':.1,'humidity':.5}
POLICY={2:dict(duty=.75,minimum=1.,maximum=10.,off=5.,horizon=10.),
        3:dict(duty=.15,minimum=5.,maximum=10.,off=60.,horizon=30.),
        4:dict(duty=.2,minimum=.25,maximum=.75,off=5.,horizon=90.)}


class NativeEngineeringOwner:
    def __init__(self,app,pair):
        self.app=app;self.pair=pair;self.rows=deque(maxlen=1024)
        self.approval=None;self.signature=None;self.context=None
        self.quality={};self.last_profile=None;self.last_sequence=-1
        self.status='disabled_unqualified';self.last_metrics={}
        self.path=Path(app.data_dir)/('native-engineering-'+pair+'.json')
        self.deployment=None;self.deployment_signature=None
        self.auto_accepted_scope=None
        self.fault_trials=set()
        self.dry_starts_300=0
        self.recent_mist_carry={}  # Root-attested physical carry; never reset by solver/target/epoch.
        self.native_now=None;self.published_scope=None

    @staticmethod
    def policy_digest():
        from native_qualification import digest
        return digest(dict(schema=SCHEMA,policy=POLICY,window=WINDOW_S,gap=MAX_GAP_S,
            quality=QUALITY,response_floor=RESPONSE_FLOOR,implementation=IMPLEMENTATION_SHA256))

    def _load_deployment(self):
        """One-time reviewed physical acceptance can enable future auto-enrollment.

        Reuse the existing bounded, owned-directory/hash validators. No per-run
        manual artifact is needed afterward; every run still earns local actual
        quality, and no physical history/certificate is transferred.
        """
        if not self._disk_idle():return
        provider=getattr(self.app,'_native_qualification',None)
        if provider is None:return
        from native_qualification import BACKUP_SHA
        path=Path(self.app.data_dir)/'native-engineering-deployment.json'
        try:
            st=path.stat();signature=(st.st_mtime_ns,st.st_size)
            if signature==self.deployment_signature:return
            doc,raw=provider._read(path,16384)
            evidence=provider._document(doc.get('evidence_path'),doc.get('evidence_sha256'))
            if (doc.get('schema')!=SCHEMA or not isinstance(doc.get('acceptance_id'),str)
                    or not 1<=len(doc['acceptance_id'])<=128 or doc.get('backup_sha256')!=BACKUP_SHA
                    or doc.get('policy_sha256')!=self.policy_digest()
                    or evidence.get('schema')!='native-engineering-physical-evidence-v1'
                    or evidence.get('result')!='PASS' or not isinstance(evidence.get('review_id'),str)
                    or not 1<=len(evidence['review_id'])<=128
                    or evidence.get('backup_sha256')!=BACKUP_SHA
                    or evidence.get('policy_sha256')!=self.policy_digest()
                    or evidence.get('acceptance_scope')!={k:doc.get(k) for k in ('temperature_range','target_ranges','directions')}
                    or not isinstance(evidence.get('raw_artifacts'),list) or not 1<=len(evidence['raw_artifacts'])<=8):
                raise ValueError('Engineering deployment lacks reviewed physical evidence')
            for row in evidence['raw_artifacts']:provider._raw_document(row.get('path'),row.get('sha256'))
            self.deployment=doc;self.deployment_signature=signature
        except (OSError,ValueError,TypeError,KeyError):
            self.deployment=None;self.deployment_signature=None

    def _scope(self,source,epoch):
        a=self.app._native_context;l=self.app._native_ledger
        if a.profile is not None:self.last_profile=a.profile[1]
        return (l.session_id,(self.app.run or {}).get('id'),l.target_revision,l.stop_revision,
                self.last_profile,source,epoch)

    def _deployment_accepted(self,target,temperature,direction=None):
        from native_qualification import BACKUP_SHA
        r=self.deployment or DEPLOYMENT_ACCEPTANCE
        try:
            return bool(isinstance(r,dict) and r.get('acceptance_id') and r.get('schema')==SCHEMA
                and r.get('backup_sha256')==BACKUP_SHA
                and r['temperature_range'][0]<=temperature<=r['temperature_range'][1]
                and r['target_ranges'][self.pair][0]<=target<=r['target_ranges'][self.pair][1]
                and (direction is None or direction in r['directions'][self.pair]))
        except (KeyError,TypeError,IndexError):return False

    def _disk_idle(self):
        frame=self.app._native_ledger.frame;mist=getattr(self.app,'_mist',None)
        return bool(frame is not None and all(row[-1] for row in frame.channels)
            and (mist is None or not mist.active and not mist.deadline.off_required))

    def _read_disk(self,now,scope):
        try:
            stat=self.path.stat();signature=(stat.st_mtime_ns,stat.st_size)
            if signature!=self.signature:
                if stat.st_size>16384:raise ValueError('oversized approval')
                doc=json.loads(self.path.read_text(encoding='utf-8'))
                if not isinstance(doc,dict):raise ValueError('approval must be an object')
                expected=('session_id','run_id','target_revision','stop_revision','profile_digest','source_sha256','source_epoch')
                if (doc.get('schema')!=SCHEMA or not isinstance(doc.get('approval_id'),str)
                        or not 1<=len(doc['approval_id'])<=128 or doc.get('pair')!=self.pair
                        or tuple(doc.get(k) for k in expected)!=scope or doc.get('mode') not in ('observe','trial','auto','fault')
                        or doc.get('trial_engine','backup') not in ('backup','primary')
                        or not finite(doc.get('expires_at')) or not now<doc['expires_at']<=now+1800.
                        or not isinstance(doc.get('directions'),list) or not doc['directions']
                        or any(type(x) is not int or x not in ((1,) if self.pair=='temperature' else (-1,1)) for x in doc['directions'])
                        or not all(isinstance(doc.get(k),list) and len(doc[k])==2
                            and all(finite(v) for v in doc[k]) and doc[k][0]<=doc[k][1]
                            for k in ('temperature_range','target_range','pv_range'))):
                    raise ValueError('unbound engineering approval')
                carry=doc.get('recent_mist_carry_s');carry_id=doc.get('recent_mist_carry_id')
                if carry is not None:
                    if (not finite(carry) or carry<0. or not isinstance(carry_id,str) or not 1<=len(carry_id)<=128):
                        raise ValueError('unbound recent native MIST carry')
                    old=self.recent_mist_carry.get(carry_id)
                    if old is not None and old['seconds']!=carry:raise ValueError('immutable carry identity changed')
                    if old is None:
                        if len(self.recent_mist_carry)>=32:raise ValueError('carry lineage exhausted')
                        self.recent_mist_carry[carry_id]=dict(seconds=carry,received_at=now)
                if (self.pair=='humidity' and doc['mode']=='trial' and carry is None
                        and doc.get('unknown_recent_wetting_approved') is not True):
                    raise ValueError('trial needs retained recent carry or explicit unknown-history engineering approval')
                self.approval=doc;self.signature=signature
        except FileNotFoundError:
            self.approval=None;self.signature=None
        except (OSError,ValueError,TypeError,KeyError):
            self.approval=None;self.signature=None;self.status='invalid_approval'

    def _read(self,now,scope,target,temperature):
        # No filesystem stat/read/hash during ANY actual output/deadline.
        # The cached request still loses scope/expiry every frame in memory.
        if self._disk_idle():self._read_disk(now,scope)
        doc=self.approval
        if doc and (now>=doc['expires_at'] or target is None
                or not doc['temperature_range'][0]<=temperature<=doc['temperature_range'][1]
                or not doc['target_range'][0]<=target<=doc['target_range'][1]):
            self.approval=None

    def observe(self,now,target,source,epoch):
        l=self.app._native_ledger;a=self.app._native_context;f=l.frame
        self.native_now=now
        scope=self._scope(source,epoch)
        if scope!=self.context:
            same_native=bool(self.context and scope[:5]==self.context[:5])
            # Independent backup performance is not primary model/source state.
            # Primary-source quality never crosses a source/epoch change.
            self.quality={k:v for k,v in self.quality.items() if same_native and k[0]=='backup'}
            if not same_native:self.auto_accepted_scope=None
            self.context=scope;self.rows.clear();self.approval=None;self.signature=None
        supervisor=getattr(self.app,'supervisor',None)
        if (not isinstance(source,str) or len(source)!=64 or getattr(self.app,'mode',None)!='serial'
                or not getattr(self.app,'control_owned',False) or supervisor is None
                or not supervisor.armed or supervisor.fault or supervisor.control_mode!='hold'
                or supervisor.control_engine!='software' or getattr(self.app,'_stopping',False)
                or getattr(self.app,'pending_stops',False)
                or f is None or target is None or l.stop_latched or l.outputs_uncertain
                or self.app.emergency.is_set() or not 0.<=now-f.observed_at<=3.):
            self.rows.clear();self.quality.clear();self.status='required_facts_unavailable';return
        ids=(1,2) if self.pair=='temperature' else (3,4)
        values=[f.channels[i-1][1] for i in ids+(1,2)]
        if any(not finite(v) for v in values):
            self.rows.clear();self.quality.clear();return
        pv=(values[0]+values[1])/2.;temperature=(values[2]+values[3])/2.
        self._load_deployment()
        self._read(now,scope,target,temperature)
        publication=(self.context,self.signature)
        if isinstance(self.app.run,dict) and publication!=self.published_scope:
            self.app.run.setdefault('native_engineering',{})[self.pair]=self.snapshot()
            self.app._metadata_dirty=True;self.published_scope=publication
        if (self.approval and self.approval['mode']=='auto'
                and any(k[0]=='backup' for k in self.quality)):
            self.auto_accepted_scope=scope[:5]
        if self.approval and not self.approval['pv_range'][0]<=pv<=self.approval['pv_range'][1]:
            self.approval=None;self.quality.clear();self.status='out_of_scope'
        if f.sequence==self.last_sequence:return
        self.last_sequence=f.sequence
        # Physical starts belong to the pump, not a solver/owner/target epoch.
        # A first native positive frame is a real start even before elapsed
        # positive duration has accumulated. Permissions/CSV rows do not count.
        self.dry_starts_300=len({r.permission_id for r in l.issues if r.channel==3
            and now-300.<=l.issue_first_positive.get(r.permission_id,float('-inf'))<=now})
        if self.dry_starts_300>5:
            self.quality.pop(('primary',-1),None);self.quality.pop(('backup',-1),None)
        if not self.rows or f.observed_at-self.rows[-1][0]>=2.5:
            self.rows.append((f.observed_at,pv,target,temperature,f.sequence))
        while self.rows and now-self.rows[0][0]>900.:self.rows.popleft()
        if not (self.approval or self._deployment_accepted(target,temperature)):
            self.status='disabled_unqualified';return
        rows=[r for r in self.rows if now-r[0]<=WINDOW_S]
        if len(rows)<60 or rows[-1][0]-rows[0][0]<WINDOW_S-5.:return
        if any(not 0.<b[0]-a[0]<=MAX_GAP_S for a,b in zip(rows,rows[1:])):return
        for first,last,ch in l.gaps:
            if ch not in ids or last<=rows[0][0] or first>=rows[-1][0]:continue
            # A true owned zero->first-positive uncertainty window is already
            # paid as possible input; it is NOT fabricated observed energy or
            # a missing frame in the tracking trace. Other missing output/input
            # spans cannot be used to enroll clean actual performance.
            owned=any(r.channel==ch and r.session_id==l.session_id
                and r.target_revision==l.target_revision and r.stop_revision==l.stop_revision
                and r.issued_at<=first<last<=l.issue_first_positive.get(r.permission_id,float('-inf'))+1e-9
                and l.issue_possible.get(r.permission_id,0.)+1e-9>=last-first
                and r.permission_id in l.off_confirmations for r in l.issues)
            if not owned:return
        if max(r[3] for r in rows)-min(r[3] for r in rows)>1.:return
        errors=[r[1]-r[2] for r in rows];absolute=sorted(abs(v) for v in errors)
        tm=sum(r[0] for r in rows)/len(rows);vm=sum(r[1] for r in rows)/len(rows)
        den=sum((r[0]-tm)**2 for r in rows)
        trend=60.*sum((r[0]-tm)*(r[1]-vm) for r in rows)/den if den else 0.
        band,maximum,bias,slope=QUALITY[self.pair]
        metrics=dict(at=now,first=rows[0][0],sequence=rows[-1][4],context=scope,
                     p95=absolute[math.ceil(.95*len(rows))-1],maximum=absolute[-1],
                     bias=sum(errors)/len(errors),trend=trend,frames=len(rows))
        metrics['tracking_pass']=bool(metrics['p95']<=band and metrics['maximum']<=maximum
            and abs(metrics['bias'])<=bias and abs(trend)<=slope)
        self.last_metrics=metrics
        if not metrics['tracking_pass']:return
        directions=self.approval['directions'] if self.approval else ((1,) if self.pair=='temperature' else (-1,1))
        for direction in directions:
            ch=2 if self.pair=='temperature' else 4 if direction>0 else 3
            for owner in ('primary','backup'):
                from native_qualification import BACKUP_SHA
                actual=[r for r in l.issues if r.channel==ch and r.session_id==l.session_id
                    and r.target_revision==l.target_revision and r.stop_revision==l.stop_revision
                    and r.source.startswith(owner+':') and r.source_sha256
                    and r.source_epoch==scope[-1]
                    and r.source_sha256.upper()==(source.upper() if owner=='primary' else BACKUP_SHA.upper())
                    and self.rows[0][0]<=l.issue_first_positive.get(r.permission_id,float('-inf'))
                    and l.off_confirmations.get(r.permission_id,float('inf'))<=rows[-1][0]
                    and l.issue_actual.get(r.permission_id,0.)>0.]
                if len(actual)<2:continue  # Stable PV or code health alone never enrolls.
                if ch==3 and self.dry_starts_300>5:continue
                if owner=='backup' and any(':engineering:' not in r.source for r in actual):continue
                if owner=='backup' and any(r.qualified_at_admission or
                        r.mode!=('SHORT' if ch==4 else 'NORMAL') or not
                        POLICY[ch]['minimum']<=r.nominal_s<=POLICY[ch]['maximum'] for r in actual):continue
                corrected=[]
                for issue in actual:
                    first=l.issue_first_positive[issue.permission_id]
                    before=[r[1] for r in self.rows if first-30.<=r[0]<first]
                    after=[r for r in self.rows if first+5.<=r[0]<=first+120.]
                    if len(before)<4 or len(after)<4:continue
                    baseline=sum(before)/len(before);blocks=[]
                    for index in range(0,len(after)-3,4):
                        block=after[index:index+4];blocks.append(sum(r[1] for r in block)/len(block))
                    floor=RESPONSE_FLOOR[self.pair]
                    if blocks and max(direction*(value-baseline) for value in blocks)>=floor:
                        corrected.append(issue.permission_id)
                if len(corrected)<2:continue  # Real corrective motion, NOT causal gain identification.
                key=(owner,direction)
                previous=self.quality.get(key)
                if previous is None or (rows[0][0]>previous['at'] and
                        not set(r.permission_id for r in actual)<=set(previous['requests'])):
                    self.quality[key]=dict(metrics,first=min(l.issue_first_positive[r.permission_id] for r in actual),
                        requests=tuple(r.permission_id for r in actual),context=scope,
                        corrective_requests=tuple(corrected),
                        temperature=(min(r[3] for r in rows)-1.,max(r[3] for r in rows)+1.),
                        target=(target-5.,target+5.))
        self.status='qualified_engineering_tracking' if any(k[0]=='backup' for k in self.quality) else 'collecting_actual_quality'
        if isinstance(self.app.run,dict):
            self.app.run.setdefault('native_engineering',{})[self.pair]=self.snapshot()
            self.app._metadata_dirty=True

    def trial(self,now):
        return bool(self.approval and self.approval['mode']=='trial' and now<self.approval['expires_at'])

    def trial_engine(self):
        return (self.approval or {}).get('trial_engine','backup')

    def evaluate_trial(self,runtime,facts,source):
        """Explicit ROOT qualification owner switch, never automatic health."""
        if facts.stop_requested:return runtime.evaluate(facts)
        port=runtime.primary;observer=getattr(port,'actual_observer',None) if port is not None else None
        if self.trial_engine()=='primary':
            if runtime.mode=='backup' and (facts.active_direction or not facts.handoff_safe):
                runtime.pending=runtime._wait(facts,'controlled_primary_trial_off_handoff')
                return runtime.pending  # OFF first; never adopt/extend a foreign paid NORMAL lease.
            if (observer is None or not observer.reviewed_primary or runtime._is_quarantined(port)
                    or observer.source_sha256.upper()!=str(source).upper()
                    or not facts.active_direction and not self.app._native_context.matches(facts.native_attestation,facts.now)):
                runtime.pending=runtime._wait(facts,'controlled_primary_trial_unavailable')
                return runtime.pending
            from algorithm_runtime import AlgorithmFault
            try:
                proposal=runtime._propose(port,facts)  # ONE real step, no hypothetical input.
                if observer.last_reference is not None:
                    observer.last_reference=replace(observer.last_reference,root_primary_trial=True)
                runtime.pending=runtime._pack(facts,'primary',proposal.decision,proposal,port)
                return runtime.pending
            except AlgorithmFault as exc:
                runtime._fault(facts,exc)
                return runtime._evaluate_backup(facts,controlled_trial=True)
        if runtime.mode!='backup' and observer is not None and observer.postfault_after is None:
            observer.arm_postfault(facts)  # Root trial handoff, not an invented algorithm fault.
        return runtime._evaluate_backup(facts,controlled_trial=True)

    def retained_mist_carry(self,now):
        return sum(r['seconds'] for r in self.recent_mist_carry.values() if 0.<=now-r['received_at']<=900.)

    def effective_wetting(self,now,channel=4):
        value=self.app._native_ledger.rolling_exposure_upper(now,channel=channel)
        return value+(self.retained_mist_carry(now) if channel==4 else 0.)

    def take_controlled_fault(self,facts,source,epoch):
        """One explicit pure-failure trial, after actual backup qualification.

        No normal-mode injection, transport failure, step replay or resource
        mutation. The runtime owns quarantine/recovery; native paid history stays.
        """
        doc=self.approval
        if (not doc or doc['mode']!='fault' or facts.now>=doc['expires_at']
                or doc['approval_id'] in self.fault_trials or len(self.fault_trials)>=32
                or facts.stop_requested or facts.active_direction or not facts.handoff_safe
                or self.context is None or (source,epoch)!=self.context[-2:]
                or not self.app._native_context.matches(facts.native_attestation,facts.now)
                or not self.qualified(facts.now,facts.target)):
            return False
        self.fault_trials.add(doc['approval_id'])
        self.status='controlled_simulated_pure_failure'
        return True

    def inject_controlled_fault(self,runtime,gate,facts):
        # Writer scope contains native validation + retirement only. The fresh
        # brain factory/probe runs later OUTSIDE this lock. Stop/epoch changes
        # cannot turn an old trial request into a fault against a new source.
        with gate.write_gate:
            if not self.approval or self.approval['mode']!='fault':return False
            if self.context is None or self.context[-2:]!=(gate.source_sha256,gate.source_epoch):return False
            gate._fresh(facts,require_token=True)
            if not self.take_controlled_fault(facts,gate.source_sha256,gate.source_epoch):return False
            from algorithm_runtime import AlgorithmFault
            runtime._fault(facts,AlgorithmFault('CONTROLLED_SIMULATED_PURE_DECISION_FAILURE'))
        return True

    def recover_controlled_fault(self,runtime,facts):
        from algorithm_runtime import AlgorithmFault
        try:runtime._recover(facts)  # One factory/replay; never a second imperative step.
        except AlgorithmFault as exc:runtime._fault(facts,exc)
        return runtime._evaluate_backup(facts)  # Already qualified; physical exceptions propagate.

    def _earned(self,direction,now,target,temperature,owner='backup'):
        r=self.quality.get((owner,direction))
        # Once the unchanged independent controller/policy has passed a real
        # deployment trial, future sessions still need fresh local actual
        # primary tracking before automatic use. This is a conditional policy
        # transfer, NOT a transferred physical response/tail certificate.
        if r is None and owner=='backup' and self._deployment_accepted(target,temperature,direction):
            r=self.quality.get(('primary',direction))
        matches=bool(r and (r['context'][:5]==self.context[:5] if owner=='backup' else r['context']==self.context))
        return bool(matches and 0.<=now-r['at']<=14400.
            and r['temperature'][0]<=temperature<=r['temperature'][1] and r['target'][0]<=target<=r['target'][1])

    def limits(self,now,target,source,epoch,*,reserve_s=3.):
        from native_qualification import digest
        self.observe(now,target,source,epoch)
        l=self.app._native_ledger;a=self.app._native_context;f=l.frame
        if target is None or f is None or a.profile is None or l.stop_latched or l.outputs_uncertain:return ()
        ids=(1,2) if self.pair=='temperature' else (3,4)
        pv=sum(f.channels[i-1][1] for i in ids)/2.;T=sum(f.channels[i][1] for i in (0,1))/2.
        directions=self.approval['directions'] if self.approval else ((1,) if self.pair=='temperature' else (-1,1))
        out=[]
        for d in directions:
            earned=self._earned(d,now,target,T)
            if not (earned or self.trial(now)):continue
            ch=2 if self.pair=='temperature' else 4 if d>0 else 3;p=POLICY[ch]
            active=not f.channels[ch-1][-1]
            reserve=(1. if active else 1.5 if ch==4 else reserve_s)
            recent=[r for r in l.issues if r.channel==ch and r.nominal_s is not None
                and r.permission_id in l.off_confirmations and r.permission_id in l.issue_first_positive
                and (r.mode=='NORMAL' or r.permission_id in l.completed_timing_receipts)][-8:]
            if recent:
                off=max(max(0.,l.issue_actual[r.permission_id]-r.nominal_s) for r in recent)
                onset=max(l.issue_possible[r.permission_id] for r in recent)
                reserve=max(reserve,off if active else off+onset)
            mode='SHORT' if ch==4 else 'NORMAL'
            used=self.effective_wetting(now,channel=ch)
            if not finite(used):continue
            provenance='engineering:'+digest((self.context,d))[:24]
            pending=l.pending_positive_upper(now) if ch==4 else None
            off_at=l.off_since.get(ch)
            rest=max(l.remaining_off(ch,now),max(0.,p['off']-(now-off_at))) if off_at is not None else p['off']
            out.append(DoseLimit(d,mode,p['minimum'],p['maximum'],reserve,16.,0.,0.,0.,
                max(0.,900.*p['duty']-used),0. if active else rest,False,
                provenance,a.revision,p['off'],True,p['duty'],p['horizon'],pending))
        return tuple(out)

    def qualified(self,now,target):
        f=self.app._native_ledger.frame
        if f is None or target is None:return False
        ids=(1,2) if self.pair=='temperature' else (3,4)
        pv=sum(f.channels[i-1][1] for i in ids)/2.;T=sum(f.channels[i][1] for i in (0,1))/2.
        d=1 if target>=pv else -1
        directions=((1,) if self.pair=='temperature' else (-1,1)) if abs(target-pv)<=(.15 if self.pair=='temperature' else 2.) else (d,)
        return any(bool((self._deployment_accepted(target,T,direction)
            or self.auto_accepted_scope==self.context[:5] or self.approval and self.approval['mode']=='auto')
            and self._earned(direction,now,target,T)) for direction in directions)

    def needs_profile(self,now):
        return bool(self.trial(now) or self.quality)

    def authorizes(self,limit,facts,decision):
        from native_qualification import digest
        l=self.app._native_ledger;a=self.app._native_context
        if (not limit.engineering or l.stop_latched or l.outputs_uncertain or a.profile is None
                or self.context is None or facts.key!=(l.session_id,l.sequence,l.target_revision,l.stop_revision)
                or facts.session_id!=self.context[0] or facts.target_revision!=self.context[2]
                or facts.stop_revision!=self.context[3] or a.profile[1]!=self.context[4]
                or limit.provenance!='engineering:'+digest((self.context,decision.direction))[:24]
                or not (self.trial(facts.now) or self.qualified(facts.now,facts.target))):return False
        ch=2 if self.pair=='temperature' else 4 if decision.direction>0 else 3
        p=POLICY[ch];exposure=decision.nominal_s+limit.reserve_s
        off_at=l.off_since.get(ch)
        return bool(p['minimum']<=decision.nominal_s<=p['maximum']
            and self.effective_wetting(facts.now,channel=ch)+exposure<=900.*p['duty']
            and l.remaining_off(ch,facts.now)<=0. and off_at is not None and facts.now-off_at>=p['off']
            and decision.duty<=p['duty']+1e-9)

    def lease(self,now):
        l=self.app._native_ledger;a=self.app._native_context
        if a.profile is None:return None
        for r in reversed(l.issues):
            if ':engineering:' not in r.source or r.exposure_upper_s is None:continue
            ch=r.channel
            if (ch in (1,2))!=(self.pair=='temperature'):continue
            if l.dispatched_open_issue(ch) is not r:continue
            remaining=max(0.,r.exposure_upper_s-l.issue_actual[r.permission_id]-l.issue_possible[r.permission_id])
            expiry=r.issued_at+15.+r.exposure_upper_s
            first=l.issue_first_positive.get(r.permission_id)
            if first is not None:expiry=min(expiry,first+r.nominal_s+1.)
            lease=NativeAdmissionLease('native-issued-admission-v1',r.permission_id,l.session_id,
                r.target_revision,r.stop_revision,a.profile[1],1 if ch in (2,4) else -1,r.mode,
                r.source.split(':',1)[1],r.exposure_upper_s,remaining,expiry)
            if l.matches_admission_lease(lease,now):return lease
        return None

    def primary_quality(self,facts,postfault_at):
        if facts.target is None:return None
        direction=1 if facts.target>=facts.pv else -1
        if self.pair=='temperature' and direction<0:direction=1  # Passive cooling never issues CH1.
        directions=((1,) if self.pair=='temperature' else (-1,1)) if abs(facts.target-facts.pv)<=(.15 if self.pair=='temperature' else 2.) else (direction,)
        for direction in directions:
            if not self._earned(direction,facts.now,facts.target,facts.temperature,owner='primary'):continue
            backup=self.quality.get(('backup',direction))
            tracking=self.last_metrics
            if not (backup and self._earned(direction,facts.now,facts.target,facts.temperature)
                    and tracking.get('context')==self.context and tracking.get('tracking_pass')
                    and tracking['first']>=postfault_at and 0.<=facts.now-tracking['at']<=3.):continue
            return dict(sequence=tracking['sequence'],at=tracking['at'],evidence_id='engineering-quality:'+repr((backup['requests'],tracking['first'],tracking['sequence'])),
                        context=self.context)
        return None

    def snapshot(self):
        return dict(schema=SCHEMA,policy_sha256=self.policy_digest(),status=self.status,dry_starts_300=self.dry_starts_300,
            mode=(self.approval or {}).get('mode'),trial_engine=self.trial_engine(),recent_mist_carry=list(self.recent_mist_carry.values()),
            native_now=self.native_now,live_context=(dict(zip(('session_id','run_id','target_revision','stop_revision',
                'profile_digest','source_sha256','source_epoch'),self.context)) if self.context else None),
            deployment_accepted=bool(self.deployment or DEPLOYMENT_ACCEPTANCE),quality=[dict(owner=k[0],direction=k[1],**v) for k,v in self.quality.items()],
            metrics=self.last_metrics,not_claimed='No latent-history upper, point gain, CF, NET or response certificate')
