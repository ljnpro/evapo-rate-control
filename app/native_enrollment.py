"""Automatic native enrollment: whole isolated actual episodes to a narrow bound, or an honest wait.

Method. Each closed native request is reduced to one summary from native frames, issues and receipts
only: never primary state. Two whole episodes of one exact waveform/context freeze a response upper
from TRAIN alone. Two later untouched episodes must then sit under that frozen bound, each with a
clear response. Only then does one scope exist, for that waveform, that T and PV, this session.

A frozen bound on disk is only a hypothesis for a later session. Fresh episodes must still validate
it, and only this session's requests can ever appear in a certificate. Physical-unit continuity is
not assumed: a different unit simply fails prospective validation. Nothing here issues input.

Carry. MIST scope keeps the native ledger's own full pending. DRY and heat have no such ledger, so
their finite pending needs two things this method cannot get from PV: a bound on unknown history before
this session, and a validated class covering every input since. PV sees only hidden carry plus unknown
load together, so a flat PV bounds neither. Without both, the scope waits and says exactly why.
"""
import json
import math
import os
from types import SimpleNamespace

from native_ledger import NativeSafetyError

SCHEMA='native-enrollment-v1'
# Declared before any check. RAW's own isolation sizes, the planner's own signal floor and native
# DoseLimit uncertainty. The scope widths and expiry are engineering choices for root review.
BASELINE_S=60.
SETTLE_S=270.
QUIET_S=270.
MIN_BASELINE=8
MIN_RESPONSE=12
MAX_FRAME_GAP_S=15.
TEMPERATURE_MOTION=1.
SIGNAL_FLOOR=.2
NOISE_FLOOR=.05
BAND=.25
TRAIN=2
VALID=2
TIMING_ROWS=3
T_SCOPE=1.
PV_SCOPE=3.
RH_SCOPE=3.
LENGTH_SCOPE=.25
LENGTH_SCOPE_BLOCK=2.
EXPIRY_S=14400.
TAIL_S=90.
# A conditional family for heat or DRY, by channel, shaped like NativeStartupHistory's 16/90/90: a
# declared engineering assumption, not a measurement. In PRIOR_CANDIDATE it only gets checked against new
# actual OFFs and reported. In PRIOR_FAMILY, with a root acceptance_id, it can back a scope. Both ship empty.
PRIOR_FAMILY={}
PRIOR_CANDIDATE={}
FAMILY_FIELDS=('g','delay_s','tau_s','exposure_upper_s','temperature_range','pv_range','evidence_sha256')
# Hold heat pulses never get a quiet window. A block is this many closed pulses in a row, reduced together.
HEAT_BLOCK=8
HEAT_LEVEL_S=6.
CHANNELS={2:('temperature',1),3:('humidity',-1),4:('humidity',1)}
PAIRS={'temperature':(1,2),'humidity':(3,4)}
MAX_COHORTS=16
MAX_FILE=262144


def _mean(values):return sum(values)/len(values)


class NativeEnrollment:
    def __init__(self,provider,path):
        self.provider=provider;self.path=path;self.cohorts=[];self.classified=set()
        self.reasons={};self.references=[];self.loaded=False;self.storage=None;self._next_at=float('-inf');self._serial=0
        self.family_revoked={};self.family_checks={};self.heat_run=[]

    @staticmethod
    def _well_formed(record):
        return isinstance(record,dict) and all(k in record for k in FAMILY_FIELDS) and record['g']>0. and record['tau_s']>0. and record['delay_s']>=0.

    def _family(self,channel):
        """The accepted family for this channel, unless actual response has revoked it this session."""
        record=PRIOR_FAMILY.get(channel)
        if not self._well_formed(record) or not record.get('acceptance_id') or channel in self.family_revoked:return None
        return record

    @staticmethod
    def _survival(record,age):
        return record['g']*(record['delay_s']+record['tau_s'])*math.exp(-max(0.,age-record['delay_s'])/record['tau_s'])

    def _settle(self,channel):
        """A validated family's own window when one exists; RAW's 270s otherwise."""
        record=self._family(channel)
        return min(SETTLE_S,max(60.,record['delay_s']+3.*record['tau_s'])) if record else SETTLE_S

    def _kernel(self,channel):
        record=self._family(channel)
        return (record['delay_s'],record['tau_s']) if record else (TAIL_S,TAIL_S)

    def _check_family(self,r,end,now):
        """Every actual OFF tests the family, accepted or candidate. Only an accepted one has anything to lose."""
        channel=r.channel;accepted=PRIOR_FAMILY.get(channel);record=accepted if self._well_formed(accepted) else PRIOR_CANDIDATE.get(channel)
        if not self._well_formed(record) or channel not in (2,3):return
        p=self.provider;l=p.app._native_ledger;pair,direction=CHANNELS[channel];ids=PAIRS[pair]
        used=l.issue_actual.get(r.permission_id,0.)+l.issue_possible.get(r.permission_id,0.)
        row=self.family_checks.setdefault(str(channel),dict(checked=0,exceeded=0,out_of_scope=0,censored=0,last=None))
        following=[x.issued_at for x in l.issues if x.channel in ids and x.issued_at>end]
        stop=min(following+[end+record['delay_s']+3.*record['tau_s']])
        points=[]
        for f in l.frames:
            if end<=f.observed_at<=stop:
                a,b=(f.channels[ids[0]-1][1],f.channels[ids[1]-1][1])
                if a is None or b is None:points=[];break
                points.append((f.observed_at,(a+b)/2.,(f.channels[0][1]+f.channels[1][1])/2. if f.channels[0][1] is not None and f.channels[1][1] is not None else None))
        if len(points)<3:
            row['censored']+=1;return
        if (used>record['exposure_upper_s'] or not record['pv_range'][0]<=points[0][1]<=record['pv_range'][1]
                or points[0][2] is None or not record['temperature_range'][0]<=points[0][2]<=record['temperature_range'][1]):
            row['out_of_scope']+=1;return
        row['checked']+=1;best=float('-inf')
        for at,value,_ in reversed(points):
            best=max(best,direction*value);left=best-direction*value
            if left>self._survival(record,at-end)+max(BAND,record.get('pv_step',0.)):
                row['exceeded']+=1;row['last']=dict(issue=r.permission_id,age=at-end,left=left,allowed=self._survival(record,at-end))
                if record is accepted and record.get('acceptance_id') and channel not in self.family_revoked:
                    self.family_revoked[channel]=row['last'];self._note(channel,'prior_family_revoked')
                    for c in self.cohorts:
                        if c['channel']==channel and c['certificate_id']:
                            p.quarantine_enrolled(c['certificate_id'],now);c.update(state='VALID',valid=[],certificate_id=None,expires_at=None,frozen_at=now)
                return

    def _heat_block(self,issues):
        """Consecutive hold pulses as one summary. Rise is each pulse's own peak above its own pre-pulse level."""
        l=self.provider.app._native_ledger;first=issues[0];rises=[];actuals=[];useds=[];starts=[];noise=NOISE_FLOOR
        ends=[l.off_confirmations[r.permission_id] for r in issues]
        begin=l.issue_first_positive.get(first.permission_id)
        if begin is None:return None,'no_positive_mv'
        if len({(r.mode,r.execution_context,r.target_revision,r.stop_revision,r.session_id) for r in issues})>1:return None,'context_changed'
        frames=[f for f in l.frames if begin-HEAT_LEVEL_S<=f.observed_at<=ends[-1]+HEAT_LEVEL_S]
        if any(b.observed_at-a.observed_at>MAX_FRAME_GAP_S for a,b in zip(frames,frames[1:])) or len(frames)<HEAT_BLOCK:return None,'frame_gap'
        if any(f.target_revision!=first.target_revision or f.stop_revision!=first.stop_revision for f in frames):return None,'context_changed'
        if any(c in (1,3,4) and p>0. and b>begin and a<ends[-1] for a,b,c,p in l.intervals):return None,'overlap'
        if any(c in (1,2,3,4) and b>begin and a<ends[-1] and not any(r.issued_at<=a and b<=e for r,e in zip(issues,ends)) for a,b,c in l.gaps):return None,'unknown_gap'
        def value(f):
            a,b=f.channels[0][1],f.channels[1][1];return None if a is None or b is None else (a+b)/2.
        def humidity(f):
            a,b=f.channels[2][1],f.channels[3][1];return None if a is None or b is None else (a+b)/2.
        points=[(f.observed_at,value(f),humidity(f)) for f in frames]
        if any(row[1] is None or row[2] is None for row in points):return None,'invalid_sensor'
        for index,r in enumerate(issues):
            at=l.issue_first_positive.get(r.permission_id)
            if at is None or r.permission_id not in l.enable_returns or not r.execution_context or not r.source_sha256 or not r.nominal_s:return None,'incomplete_identity'
            limit=l.issue_first_positive.get(issues[index+1].permission_id) if index+1<len(issues) else ends[-1]+HEAT_LEVEL_S
            if limit is None:return None,'incomplete_identity'
            level=[row[1] for row in points if at-HEAT_LEVEL_S<=row[0]<at];after=[row for row in points if at<=row[0]<=limit]
            if len(level)<2 or not after:return None,'frames_missing'
            base=_mean(level);peak=max(after,key=lambda row:row[1])
            noise=max(noise,math.sqrt(_mean([(v-base)**2 for v in level])))
            # A falling chamber hides rise, so the same gap's decline after its peak is added back.
            later=[row for row in after if row[0]>peak[0]]
            fall=max(0.,(peak[1]-later[-1][1])/(later[-1][0]-peak[0])) if later and later[-1][0]>peak[0] else 0.
            rises.append((peak[1]-base,peak[1]-base+fall*(peak[0]-at)))
            actuals.append(l.issue_actual[r.permission_id]);useds.append(actuals[-1]+l.issue_possible[r.permission_id]);starts.append(at-r.issued_at)
        if sum(max(0.,row[0]) for row in rises)<max(SIGNAL_FLOOR,6.*noise):return None,'no_response'
        temperatures=[row[1] for row in points];humidities=[row[2] for row in points]
        if max(useds)>LENGTH_SCOPE_BLOCK*min(useds):return None,'mixed_pulse_lengths'
        return dict(id=first.permission_id,ids=tuple(r.permission_id for r in issues),channel=2,mode=first.mode,context=tuple(first.execution_context),
            nominal=float(min(r.nominal_s for r in issues)),actual=min(actuals),used=max(useds),rise=max(row[0] for row in rises),upper_rise=max(row[1] for row in rises),
            noise=noise,temperature=_mean(temperatures),temperature_range=(min(temperatures),max(temperatures)),pv=_mean(temperatures),pv_range=(min(temperatures),max(temperatures)),
            humidity_range=(min(humidities),max(humidities)),startup=max(starts),first=begin,baseline_start=begin-HEAT_LEVEL_S,end=ends[-1],window_end=ends[-1]+HEAT_LEVEL_S,
            tail=[],tail_motion=0.,target_revision=first.target_revision,stop_revision=first.stop_revision,session_id=first.session_id),None

    def _note(self,channel,reason):
        row=self.reasons.setdefault(str(channel),{});row[reason]=row.get(reason,0)+1

    def _load(self):
        """Frozen TRAIN hypotheses only. A bad or absent file costs a fresh TRAIN and nothing else."""
        if self.loaded:return
        self.loaded=True
        try:
            with self.path.open('rb') as stream:raw=stream.read(MAX_FILE+1)
            value=json.loads(raw)
            if len(raw)>MAX_FILE or not isinstance(value,dict) or value.get('schema')!=SCHEMA or not isinstance(value.get('blocks'),list):
                raise ValueError('unrecognized enrollment file')
            required=('channel','mode','context','nominal','family','temperature','pv','used','upper')
            self.references=[dict(b,context=tuple(b['context'])) for b in value['blocks'] if isinstance(b,dict) and all(k in b for k in required)
                and b['upper']>0. and math.isfinite(b['upper'])]
        except FileNotFoundError:pass
        except (OSError,ValueError,TypeError,KeyError) as exc:self.storage='Enrollment file ignored: '+str(exc)

    def _persist(self):
        """Small frozen blocks, on the normal owner outside write gates. Failure changes no authority."""
        blocks=[dict(channel=c['channel'],mode=c['mode'],context=list(c['context']),nominal=c['nominal'],family=c['family'],temperature=c['temperature'],
            pv=c['pv'],used=c['used'],upper=c['upper'],session_id=self.provider.app._native_ledger.session_id,
            train=[dict(id=e['id'],rise=e['upper_rise'],actual=e['actual'],used_s=e['used']) for e in c['train']])
            for c in self.cohorts if c['upper'] is not None]
        seen={(b['channel'],b['mode'],tuple(b['context']),b['nominal'],b['family'],b['temperature'],b['pv']) for b in blocks}
        blocks+=[dict(b,context=list(b['context'])) for b in self.references if (b['channel'],b['mode'],b['context'],b['nominal'],b['family'],b['temperature'],b['pv']) not in seen]
        temporary=self.path.with_name(self.path.name+'.tmp')
        try:
            with temporary.open('w',encoding='utf8') as stream:json.dump(dict(schema=SCHEMA,blocks=blocks[-32:]),stream,allow_nan=False)
            os.replace(temporary,self.path);self.storage=None
        except (OSError,ValueError) as exc:self.storage='Enrollment evidence not persisted: '+str(exc)

    def _episode(self,r,end):
        """One whole isolated request as a summary, or the exact reason it isn't usable."""
        l=self.provider.app._native_ledger;key=r.permission_id;first=l.issue_first_positive.get(key)
        pair,direction=CHANNELS[r.channel];ids=PAIRS[pair];actual=l.issue_actual.get(key,0.)
        if first is None or key not in l.enable_returns or actual<=0.:return None,'no_positive_mv'
        if not isinstance(r.nominal_s,(int,float)) or r.nominal_s<=0. or not r.execution_context or not r.source_sha256:return None,'incomplete_identity'
        receipt=l.completed_timing_receipts.get(key)
        if r.mode in ('SHORT','TIMED_LONG') and receipt is None:return None,'no_natural_completion'
        settle=self._settle(r.channel);start=first-BASELINE_S;stop=end+settle;quiet=start-settle
        if l.inherited_at is None or quiet<l.inherited_at:return None,'no_history_before_baseline'
        guarded=ids+((3,4) if pair=='temperature' else ())
        for x in l.issues:
            if (x.permission_id!=key and x.channel in guarded and x.issued_at<=stop
                    and l.off_confirmations.get(x.permission_id,float('inf'))>=quiet):return None,'overlap'
        if any(c in guarded and p>0. and b>quiet and a<stop and not (r.issued_at<=a and b<=end) for a,b,c,p in l.intervals):return None,'overlap'
        if any(c in guarded and b>quiet and a<stop and not (r.issued_at<=a and b<=end) for a,b,c in l.gaps):return None,'unknown_gap'
        frames=[f for f in l.frames if start<=f.observed_at<=stop]
        if len(frames)<MIN_BASELINE+MIN_RESPONSE or frames[0].observed_at>start+MAX_FRAME_GAP_S or frames[-1].observed_at<stop-MAX_FRAME_GAP_S:return None,'frames_missing'
        if any(b.observed_at-a.observed_at>MAX_FRAME_GAP_S for a,b in zip(frames,frames[1:])):return None,'frame_gap'
        if any(f.session_id!=r.session_id or f.target_revision!=r.target_revision or f.stop_revision!=r.stop_revision for f in frames):return None,'context_changed'
        rows=[]
        for f in frames:
            values=[f.channels[i-1][1] for i in ids+(1,2)]
            if any(v is None for v in values):return None,'invalid_sensor'
            humidity=[f.channels[i][1] for i in (2,3)]
            rows.append((f.observed_at,(values[0]+values[1])/2.,(values[2]+values[3])/2.,_mean(humidity) if all(v is not None for v in humidity) else None))
        temperatures=[row[2] for row in rows]
        if pair=='humidity' and max(temperatures)-min(temperatures)>TEMPERATURE_MOTION:return None,'temperature_motion'
        if pair=='temperature' and any(row[3] is None for row in rows):return None,'invalid_sensor'
        base=[row for row in rows if row[0]<first];post=[row for row in rows if row[0]>=first]
        if len(base)<MIN_BASELINE or len(post)<MIN_RESPONSE:return None,'frames_missing'
        tm=_mean([row[0] for row in base]);level=_mean([row[1] for row in base])
        den=sum((row[0]-tm)**2 for row in base)
        slope=sum((row[0]-tm)*(row[1]-level) for row in base)/den if den else 0.
        noise=max(NOISE_FLOOR,math.sqrt(_mean([(row[1]-level-slope*(row[0]-tm))**2 for row in base])))
        if abs(slope)*settle>1.:return None,'baseline_motion'
        def smooth(index):
            block=post[max(0,index-2):index+3];return _mean([row[1] for row in block]),block[len(block)//2][0]
        net=[];level_only=[];series=[]
        for index in range(len(post)):
            value,at=smooth(index);net.append(direction*(value-level-slope*(at-tm)));level_only.append(direction*(value-level));series.append((at,net[-1]))
        rise=max(net);upper_rise=max(rise,max(level_only))
        if rise<max(SIGNAL_FLOOR,6.*noise):return None,'no_response'
        block=min(60.,settle/2.);last=[row[1] for row in post if row[0]>=stop-block];prior=[row[1] for row in post if stop-2.*block<=row[0]<stop-block]
        if not last or not prior:return None,'frames_missing'
        drift=direction*(_mean(last)-_mean(prior))
        if drift>max(.1,2.*noise):return None,'tail_open'
        # Motion still to come at each age after OFF, kept stricter when compressed: later age, largest value.
        best=float('-inf');remaining=[]
        for at,value in reversed(series):
            if at<end:break
            best=max(best,value);remaining.append((at-end,max(0.,best-value)))
        remaining.reverse();size=max(1,len(remaining)//16)
        tail=[(remaining[i:i+size][-1][0],max(row[1] for row in remaining[i:i+size])) for i in range(0,len(remaining),size)]
        # Positive MV seconds past nominal, the interval the ledger integrates, and possible onset before it.
        timing=dict(onset=l.issue_possible.get(key,0.),off=max(0.,actual-r.nominal_s)) if receipt is not None else {}
        return dict(id=key,channel=r.channel,mode=r.mode,context=tuple(r.execution_context),nominal=float(r.nominal_s),actual=actual,tail=tail,tail_motion=max(0.,drift)/60.,
            used=actual+l.issue_possible.get(key,0.),rise=rise,upper_rise=upper_rise,noise=noise,temperature=_mean(temperatures),
            temperature_range=(min(temperatures),max(temperatures)),pv=_mean([row[1] for row in rows]),pv_range=(min(row[1] for row in rows),max(row[1] for row in rows)),
            humidity_range=(min(row[3] for row in rows),max(row[3] for row in rows)) if all(row[3] is not None for row in rows) else None,
            startup=first-r.issued_at,first=first,baseline_start=start,end=end,window_end=stop,
            target_revision=r.target_revision,stop_revision=r.stop_revision,session_id=r.session_id,**timing),None

    @staticmethod
    def _compatible(row,e,family):
        return bool(row['channel']==e['channel'] and row['mode']==e['mode'] and tuple(row['context'])==e['context'] and row['family']==family
            and abs(row['temperature']-e['temperature'])<=T_SCOPE and abs(row['pv']-e['pv'])<=PV_SCOPE
            and (abs(row['used']-e['used'])<=LENGTH_SCOPE*row['used'] if e['mode']=='NORMAL' else row['nominal']==e['nominal']))

    def _cohort(self,e,family):
        for c in self.cohorts:
            if self._compatible(c,e,family):return c
        c=dict(channel=e['channel'],mode=e['mode'],context=e['context'],nominal=e['nominal'],family=family,temperature=e['temperature'],pv=e['pv'],used=e['used'],
            state='TRAIN',source='train',upper=None,train=[],valid=[],frozen_at=None,certificate_id=None,expires_at=None,contradictions=0,waiting=None,blocked_by=(),
            family_covered=(),kernel=self._kernel(e['channel']))
        reference=next((b for b in self.references if self._compatible(b,e,family)),None)
        if reference is not None:
            c.update(state='VALID',source='prior_session_hypothesis',upper=reference['upper'],frozen_at=e['first']-1e-6)
            self.references.remove(reference)
        self.cohorts.append(c);self.cohorts=self.cohorts[-MAX_COHORTS:]
        return c

    def _restart(self,c,e=None):
        """A response above a frozen bound or scope ends it. Only new TRAIN can follow."""
        c.update(state='TRAIN',source='train',upper=None,train=[e] if e else [],valid=[],frozen_at=None,certificate_id=None,expires_at=None)
        self._persist()

    @staticmethod
    def _tail_holds(c,e):
        """The pending family on one untouched window: all actual+possible input, every age after OFF.

        At each age the motion still observed to come must fit the frozen upper's survival, under the
        channel's accepted kernel or 90/90. The last-block rate is the only reading past the window.
        """
        delay,tau=c['kernel'];whole=c['upper']*e['used'];margin=2.*e['noise'];span=e['window_end']-e['end']
        def survival(age):return whole*math.exp(-max(0.,age-delay)/tau)
        return bool(all(left<=survival(age)+margin for age,left in e['tail'])
            and e['tail_motion']*tau<=survival(span)+margin)

    def _admit(self,e,c,now):
        if c['state']=='TRAIN':
            c['train'].append(e)
            if len(c['train'])>=TRAIN:
                c.update(state='VALID',upper=max((x['upper_rise']+BAND)/x['actual'] for x in c['train']),frozen_at=now)
                self._persist()
            return
        if e['first']<=c['frozen_at']:
            self._note(e['channel'],'not_prospective');return
        over=e['upper_rise']>c['upper']*e['actual']
        if over or not self._tail_holds(c,e):
            c['contradictions']+=1;self._note(e['channel'],'contradicted_frozen_bound' if over else 'tail_family_contradicted')
            if c['certificate_id']:self.provider.quarantine_enrolled(c['certificate_id'],now)
            self._restart(c,e);return
        c['valid'].append(e);c['valid']=c['valid'][-8:]

    def _ids(self,c):
        l=self.provider.app._native_ledger
        return [e for e in c['train']+c['valid'] if e['session_id']==l.session_id
            and e['target_revision']==l.target_revision and e['stop_revision']==l.stop_revision]

    def _class_upper(self,c,used):
        """The largest upper of any validated class here whose own observed input covers this run."""
        uppers=[k['upper'] for k in self.cohorts if k['channel']==c['channel'] and k['upper'] is not None
            and (k['state']=='COMPILED' or len(k['valid'])>=VALID)
            and any(used<=e['used'] for e in self._ids(k))]
        return max(uppers,default=None)

    def _anchor(self,c):
        """The accepted family for unknown history, plus ALL session input, each with a stated basis.

        Inside a validated class, a run pays that class. Inside the family's own exposure domain, a run
        pays the family's whole survival from its own OFF, and is listed as covered that way, not as
        class evidence. Longer than both, it keeps this infinite. PV only checks the family's scope, and
        never sets an amount.
        """
        from native_qualification import PendingEvidence,prefix_digest
        l=self.provider.app._native_ledger;frame=l.frame;family=self._family(c['channel'])
        if family is None:
            return None,('prior_family_revoked' if c['channel'] in self.family_revoked else 'prior_history_unbounded'),()
        if l.inherited_at is None:return None,'prior_history_unbounded',()
        ids=PAIRS[CHANNELS[c['channel']][0]];values=[frame.channels[i-1][1] for i in ids+(1,2)]
        if any(v is None for v in values):return None,'prior_family_out_of_scope',()
        pv=(values[0]+values[1])/2.;t=(values[2]+values[3])/2.
        if not family['pv_range'][0]<=pv<=family['pv_range'][1] or not family['temperature_range'][0]<=t<=family['temperature_range'][1]:
            return None,'prior_family_out_of_scope',()
        delay,tau=family['delay_s'],family['tau_s']
        upper=self._survival(family,frame.observed_at-l.inherited_at);blocked=[];covered=[]
        for x in l.issues:
            if x.channel!=c['channel']:continue
            end=l.off_confirmations.get(x.permission_id)
            if x.session_id!=l.session_id or end is None:return None,'open_or_foreign_input',()
            used=l.issue_actual[x.permission_id]+l.issue_possible[x.permission_id]
            price=self._class_upper(c,used)
            if price is None:
                if used<=family['exposure_upper_s']:
                    upper+=self._survival(family,frame.observed_at-end);covered.append(x.permission_id)
                else:blocked.append(dict(id=x.permission_id,used_s=used))
                continue
            upper+=price*used*math.exp(-max(0.,frame.observed_at-end-delay)/tau)
        if blocked:return None,'unsupported_carry',tuple(blocked)
        try:prefix=prefix_digest(l,frame.observed_at)
        except ValueError:return None,'open_or_foreign_input',()
        c['family_covered']=tuple(covered)
        return (PendingEvidence(frame.observed_at,frame.sequence,prefix,upper,delay,tau),
            frozenset(r.permission_id for r in l.issues if r.issued_at<=frame.observed_at)),None,()

    def _compile(self,c,now):
        from native_limits import NativeCeilingRegistry,NativeScopeCertificate
        from native_qualification import digest
        p=self.provider;l=p.app._native_ledger;a=p.app._native_context
        pair,direction=CHANNELS[c['channel']]
        if len(c['valid'])<VALID:return
        rows=self._ids(c);timed=c['mode'] in ('SHORT','TIMED_LONG')
        if not rows or timed and len(rows)<TIMING_ROWS:
            c['waiting']='awaiting_timing_rows' if timed else 'awaiting_current_lineage';return
        input_upper=max(e['used'] for e in rows);nominal=c['nominal']
        anchor=None
        if pair=='temperature' or direction<0:
            anchor,reason,blocked=self._anchor(c)
            if anchor is None:
                # Validated evidence stays. Whole episodes of the blocking length can still earn a class.
                if c['waiting']!=reason:self._note(c['channel'],reason)
                c.update(waiting=reason,blocked_by=blocked)
                return
        temperature=(min(e['temperature_range'][0] for e in rows)-T_SCOPE,max(e['temperature_range'][1] for e in rows)+T_SCOPE)
        pv=(min(e['pv_range'][0] for e in rows)-PV_SCOPE,max(e['pv_range'][1] for e in rows)+PV_SCOPE)
        humidity=None
        if pair=='temperature':
            humidity=(min(e['humidity_range'][0] for e in rows)-RH_SCOPE,max(e['humidity_range'][1] for e in rows)+RH_SCOPE)
        summary=dict(schema=SCHEMA,classification='AUTOMATIC_NATIVE_ENROLLMENT_NOT_MANUAL_REVIEW',source=c['source'],upper=c['upper'],
            session_id=l.session_id,requests=[i for e in rows for i in e.get('ids',(e['id'],))],family_covered=list(c['family_covered']),
            prior_family=(PRIOR_FAMILY.get(c['channel']) or {}).get('evidence_sha256') if anchor else None,
            validation=[dict(id=e['id'],rise=e['upper_rise'],actual=e['actual']) for e in c['valid']],
            train=[dict(id=e['id'],rise=e['upper_rise'],actual=e['actual']) for e in c['train']])
        evidence_sha=digest(summary);self._serial+=1
        identifier='enroll-'+evidence_sha[:16]+'-'+str(self._serial)
        minimum=nominal if timed else min(e['nominal'] for e in rows)
        certificate=NativeScopeCertificate(certificate_id=identifier,evidence_id='native-enrollment-v1:'+evidence_sha,session_id=l.session_id,
            profile_digest=a.profile[1],pair=pair,mode=c['mode'],context=c['context'],minimum_s=minimum,maximum_s=nominal if timed else input_upper,
            input_upper_s=input_upper,response_upper_per_s=c['upper'],temperature_range=temperature,pv_range=pv,
            native_request_ids=tuple(i for e in rows for i in e.get('ids',(e['id'],))),validated_at=now,expires_at=now+EXPIRY_S,
            delay_upper_s=anchor[0].delay_s if anchor else TAIL_S,tau_upper_s=anchor[0].tau_s if anchor else TAIL_S,
            continuous=pair=='humidity' and direction<0,direction=direction,humidity_range=humidity,startup_limit_s=max(e['startup'] for e in rows),
            timing_policy='native-receipt-max8-v1' if timed else None)
        try:
            trial=NativeCeilingRegistry(l,authority=a,quantum_s=p.registries[0].quantum_s if p.registries else .25,
                timed_max_s=p.registries[0].timed_max_s if p.registries else 10.)
            trial.register_native_certificate(certificate)
        except NativeSafetyError as exc:
            c['waiting']='registry: '+str(exc);self._note(c['channel'],'registry_refused');return
        if not p.install_enrolled(certificate,anchor,evidence_sha,now):
            c['waiting']='no_profile_family';return
        c.update(state='COMPILED',certificate_id=identifier,expires_at=certificate.expires_at,waiting=None,blocked_by=())
        c['timing']=[(e['end'],e.get('onset',0.),e.get('off',0.)) for e in rows]

    def poll(self,now):
        """Normal owner, known all-OFF idle, at most every 5s. Reads the ledger; issues nothing."""
        if now<self._next_at:return
        self._next_at=now+5.;self._load()
        p=self.provider;l=p.app._native_ledger;a=p.app._native_context
        if a.profile is None:return
        for r in l.issues[-256:]:
            if r.permission_id in self.classified or r.channel not in CHANNELS or r.session_id!=l.session_id:continue
            end=l.off_confirmations.get(r.permission_id)
            if end is None or now<end+self._settle(r.channel):continue
            self.classified.add(r.permission_id)
            self._check_family(r,end,now)
            family=p._profile_family(SimpleNamespace(pair=CHANNELS[r.channel][0]))
            if family is None:
                self._note(r.channel,'no_profile_family');continue
            e,reason=self._episode(r,end)
            if e is None and r.channel==2 and reason=='overlap':
                # Hold pulses repeat without a quiet window. Only a run of them can be a block.
                self.heat_run.append(r)
                if len(self.heat_run)<HEAT_BLOCK:continue
                run,self.heat_run=self.heat_run[:HEAT_BLOCK],[]
                e,reason=self._heat_block(run)
            elif r.channel==2:self.heat_run=[]
            if e is None:self._note(r.channel,reason);continue
            self._admit(e,self._cohort(e,family),now)
        for c in self.cohorts:
            if c['state']=='COMPILED':
                rec=p.bank.get(c['certificate_id'])
                carry=(p._carry_upper(rec['certificate'],rec['anchor'],now) if rec and rec['anchor'] else 0.)
                if rec is None or rec['quarantined'] or now>=c['expires_at'] or carry==float('inf'):
                    # Needs new prospective episodes after this, then a new certificate and anchor.
                    if rec is not None:p.bank.pop(c['certificate_id'],None);p._bank_next_at=float('-inf')
                    c.update(state='VALID',valid=[],certificate_id=None,expires_at=None,frozen_at=now)
            if c['state']=='VALID':self._compile(c,now)

    def timing_reserve(self,certificate,*,active,fallback):
        """The full observed maximum, always. A dose that can't pay it inside its domain waits."""
        base=certificate.certificate_id.split('~')[0]
        c=next((c for c in self.cohorts if c['certificate_id']==base),None)
        rows=(c or {}).get('timing',[])
        if len(rows)<TIMING_ROWS:return fallback
        recent=sorted(rows)[-8:]
        if active:return max(row[2] for row in recent)
        full=max(row[1]+row[2] for row in recent)
        # Float representation only: the same seconds summed in another order must not read as over domain.
        room=certificate.input_upper_s-certificate.minimum_s
        if abs(full-room)>4.*math.ulp(certificate.input_upper_s):return full
        for unused in range(8):
            if certificate.minimum_s+full<=certificate.input_upper_s and certificate.input_upper_s-full>=certificate.minimum_s:break
            full=math.nextafter(full,0.)
        return full

    def status(self):
        """Why any scope is absent, per channel and cohort. Grants nothing."""
        states=[dict(channel=c['channel'],mode=c['mode'],nominal=c['nominal'],state=c['state'],source=c['source'],train=len(c['train']),valid=len(c['valid']),
            needed_train=TRAIN,needed_valid=VALID,upper=c['upper'],temperature=c['temperature'],pv=c['pv'],waiting=c['waiting'],
            contradictions=c['contradictions'],certificate_id=c['certificate_id'],expires_at=c['expires_at'],blocked_by=list(c['blocked_by'])) for c in self.cohorts]
        return dict(compiler=SCHEMA,classification='AUTOMATIC_NATIVE_ENROLLMENT_NOT_MANUAL_REVIEW',cohorts=states,unusable=self.reasons,
            stored_hypotheses=len(self.references),storage=self.storage,prior_history_family=sorted(PRIOR_FAMILY),prior_candidate=sorted(PRIOR_CANDIDATE),
            family_checks=self.family_checks,family_revoked=self.family_revoked,
            coverage='Exact waveform and context, this session only. Continuity across sessions is never assumed.',
            earn_more='unsupported_carry: whole isolated episodes of the blocking length, or an accepted family covering that exposure. prior_history_unbounded: root acceptance of a family for that channel.')
