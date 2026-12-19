"""Native-owned, evidence-bound backup qualification import; no fitter.

An artifact is a reviewed physical-trial claim, never an automatically generated
certificate. This module checks provenance/scope and charges remaining inputs;
it does not establish a gain or certify a chamber from a cf bit. No qualifying
artifact ships with this candidate. All clocks below are native monotonic.
"""
from dataclasses import dataclass,replace
import hashlib
import json
import math
from pathlib import Path
import time

from native_ledger import NativeSafetyError

SCHEMA='native-backup-qualification-v3'
PARENT_HOST='B515AAC10F6916E740B0F3F012DC0434E75C992E044CA528CBBF52E7E80568D1'
BACKUP_SHA='7387F2E9A0EE43587074F818F0978222889D9D4544B918BC97EC3E0E103CE54B'


def finite(x):return type(x) in (int,float) and math.isfinite(x)


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()


def channel(pair,direction):
    if pair=='temperature' and direction==1:return 2
    if pair=='humidity' and direction in (-1,1):return 4 if direction==1 else 3
    raise ValueError('No compressor or unknown qualification direction')


def prefix_digest(ledger,at):
    rows=[]
    for r in ledger.issues:
        if r.issued_at>at:continue
        end=ledger.off_confirmations.get(r.permission_id)
        if end is None or end>at:raise ValueError('Pending snapshot cannot cover an open permission')
        rows.append((r.permission_id,r.channel,r.issued_at,r.source,r.nominal_s,r.mode,
            r.source_sha256,r.source_epoch,ledger.issue_actual[r.permission_id],
            ledger.issue_possible[r.permission_id],end))
    return digest(rows)


@dataclass(frozen=True)
class PendingEvidence:
    snapshot_at:float
    snapshot_sequence:int
    prefix_sha256:str
    upper_at_snapshot:float
    delay_s:float
    tau_s:float
    # A finite strictly positive future-arrival upper, including unknown prior
    # thermal/wetting history. It is NOT measured wall temperature/water.


@dataclass(frozen=True)
class OwnedRefreshPreservation:
    request_id:str
    session_id:str
    run_id:str|None
    target_revision:int
    stop_revision:int
    profile_digest:str
    invalidated_revision:int
    started_at:float


class NativeQualificationProvider:
    MAX_ARTIFACT=65536
    MAX_EVIDENCE=262144
    MAX_RAW=8*1024*1024
    def __init__(self,app,*,clock=time.monotonic):
        self.app=app;self.clock=clock;self.registries=[]
        self.signature=None;self.artifact=None;self.bound={};self.revoked=set()
        self.artifact_sha256=None
        self.seen_certificates={};self.last_scope_loss={}
        # Imported reviewed scopes the evidence marks reusable, this session only.
        self.bank={};self._bank_next_at=float('-inf');self._bank_serial=0;self._validated_reusable=frozenset()
        self._owned_refresh=None
        self.status='absent';self.reason='No reviewed physical qualification artifact'
        self._last_status_at=float('-inf')
        self.path=Path(app.data_dir)/'native-backup-qualification.json'
        from native_enrollment import NativeEnrollment
        self.enrollment=NativeEnrollment(self,Path(app.data_dir)/'native-enrollment.json')

    def attach(self,registry):
        if registry not in self.registries:self.registries.append(registry)
        registry.qualification_provider=self

    def _read(self,path,maximum):
        with path.open('rb') as stream:raw=stream.read(maximum+1)
        if len(raw)>maximum:raise ValueError('Qualification document exceeds bounded size')
        value=json.loads(raw)
        if not isinstance(value,dict):raise ValueError('Qualification document must be an object')
        return value,raw

    def _raw_document(self,name,sha):
        if not isinstance(name,str) or not isinstance(sha,str) or len(sha)!=64:
            raise ValueError('Missing frozen raw evidence identity')
        root=Path(self.app.data_dir).resolve();path=(root/name).resolve()
        if not path.is_relative_to(root):raise ValueError('Raw evidence leaves owned data directory')
        hasher=hashlib.sha256();size=0
        with path.open('rb') as stream:
            while True:
                block=stream.read(65536)
                if not block:break
                size+=len(block)
                if size>self.MAX_RAW:raise ValueError('Frozen raw qualification evidence exceeds bound')
                hasher.update(block)
        if hasher.hexdigest().lower()!=sha.lower():raise ValueError('Frozen raw evidence hash changed')

    def _document(self,name,sha):
        if not isinstance(name,str) or not isinstance(sha,str) or len(sha)!=64:
            raise ValueError('Missing immutable qualification evidence identity')
        root=Path(self.app.data_dir).resolve();path=(root/name).resolve()
        if not path.is_relative_to(root):raise ValueError('Evidence must stay in the owned data directory')
        doc,raw=self._read(path,self.MAX_EVIDENCE)
        if hashlib.sha256(raw).hexdigest().lower()!=sha.lower():raise ValueError('Evidence hash changed')
        return doc

    def _clear(self,reason):
        self._owned_refresh=None;self.bank={}
        for r in self.registries:
            for c in r.certificates:self._revoke(c,self.clock())
        self.artifact=None;self.artifact_sha256=None;self.bound={};self.status='unqualified';self.reason=str(reason)
        for r in self.registries:r.certificates=();r.requires_attestation=False;r.identity=()

    def _revoke(self,c,at):
        if c.certificate_id not in self.revoked:
            self.revoked.add(c.certificate_id)
            key=(c.pair,c.direction)
            self.last_scope_loss[key]=max(at,self.last_scope_loss.get(key,float('-inf')))
            self._receipt(dict(event='scope_revoked',at=at,certificate_id=c.certificate_id,
                artifact_sha256=self.artifact_sha256))

    def _receipt(self,row):
        if self.app.run is not None:
            rows=self.app.run.setdefault('native_qualification_history',[])
            rows.append(row);self.app.run['native_qualification_history']=rows[-32:]
            self.app._metadata_dirty=True

    def _validate(self,doc,now):
        from native_limits import NativeScopeCertificate
        app=self.app;l=app._native_ledger;a=app._native_context;run=app.run or {}
        if (getattr(app,'mode',None)!='serial' or doc.get('schema')!=SCHEMA or doc.get('parent_host_handoff_sha256')!=PARENT_HOST
                or doc.get('backup_sha256')!=BACKUP_SHA or doc.get('session_id')!=l.session_id
                or doc.get('run_id')!=run.get('id') or doc.get('target_revision')!=run.get('target_revision',0)
                or doc.get('stop_revision')!=app.stop_intent_revision or a.profile is None
                or doc.get('profile_digest')!=a.profile[1] or doc.get('result')!='PASS'):
            raise ValueError('Qualification context/source/review is absent or incompatible')
        evidence=self._document(doc.get('evidence_path'),doc.get('evidence_sha256'))
        if (evidence.get('schema')!='native-physical-qualification-evidence-v1'
                or evidence.get('classification')!='PHYSICAL_NATIVE_REVIEWED'
                or evidence.get('result')!='PASS' or not evidence.get('review_id')
                or evidence.get('session_id')!=l.session_id or evidence.get('profile_digest')!=doc['profile_digest']
                or evidence.get('run_id')!=doc['run_id'] or evidence.get('target_revision')!=doc['target_revision']
                or evidence.get('stop_revision')!=doc['stop_revision']
                or evidence.get('backup_sha256')!=BACKUP_SHA):
            raise ValueError('No compatible reviewed physical evidence')
        files=evidence.get('raw_artifacts')
        if not isinstance(files,list) or not 1<=len(files)<=8:raise ValueError('Missing frozen raw evidence')
        for row in files:
            self._raw_document(row.get('path'),row.get('sha256'))
        specs=doc.get('certificates')
        if not isinstance(specs,list) or not 1<=len(specs)<=8:raise ValueError('Missing bounded physical scopes')
        accepted=[];pending={};ids=set()
        for spec in specs:
            if not isinstance(spec,dict):raise ValueError('Invalid scope')
            fields=dict(spec);p=fields.pop('pending_evidence',None)
            for key in ('context','temperature_range','pv_range','native_request_ids','humidity_range'):
                if isinstance(fields.get(key),list):fields[key]=tuple(fields[key])
            c=NativeScopeCertificate(**fields)
            if c.certificate_id in ids or c.session_id!=doc['session_id'] or c.profile_digest!=doc['profile_digest']:
                raise ValueError('Duplicate or foreign scope')
            ids.add(c.certificate_id)
            if c.certificate_id in self.revoked:raise ValueError('Revoked immutable certificate cannot be revived')
            old=self.seen_certificates.get(c.certificate_id)
            if old is not None and old!=digest(spec):raise ValueError('Certificate identity changed')
            if len(self.seen_certificates)+len(ids)>256:raise ValueError('Bounded qualification lineage exhausted')
            attested=evidence.get('scopes',{}).get(c.certificate_id)
            if not isinstance(attested,dict) or digest(attested)!=digest(spec):
                raise ValueError('Scope differs from the reviewed physical evidence')
            channel(c.pair,c.direction)
            if (c.pair=='temperature' and (not isinstance(c.humidity_range,tuple) or len(c.humidity_range)!=2
                    or not all(finite(v) for v in c.humidity_range) or c.humidity_range[0]>c.humidity_range[1])):
                raise ValueError('Thermal qualification needs measured ambient humidity scope')
            if c.validated_at>now or c.expires_at<=now:raise ValueError('Scope has no current validity')
            loss=self.last_scope_loss.get((c.pair,c.direction))
            if loss is not None:
                fresh=[r for r in l.issues if r.permission_id in c.native_request_ids
                    and l.off_confirmations.get(r.permission_id,float('-inf'))>loss]
                if c.validated_at<=loss or not fresh:raise ValueError('New physical evidence after scope loss required')
            if c.pair=='temperature' or c.direction<0:
                if not isinstance(p,dict):raise ValueError('Missing directional prior/pending evidence')
                pe=PendingEvidence(**p)
                frame=next((f for f in l.frames if f.sequence==pe.snapshot_sequence and f.observed_at==pe.snapshot_at),None)
                if (frame is None or frame.session_id!=l.session_id or not all(r[-1] for r in frame.channels)
                        or frame.target_revision!=doc['target_revision'] or frame.stop_revision!=doc['stop_revision']
                        or not all(finite(v) for v in (pe.snapshot_at,pe.upper_at_snapshot,pe.delay_s,pe.tau_s))
                        or pe.upper_at_snapshot<=0. or pe.delay_s<0. or pe.tau_s<=0.
                        or pe.snapshot_at>c.validated_at or prefix_digest(l,pe.snapshot_at)!=pe.prefix_sha256):
                    raise ValueError('Pending upper has no exact native all-OFF history anchor')
                pending[c.certificate_id]=(pe,frozenset(r.permission_id for r in l.issues if r.issued_at<=pe.snapshot_at))
            accepted.append(c)
        reusable=evidence.get('reusable_scopes',[])
        if (not isinstance(reusable,list) or doc.get('reusable_scopes',[])!=reusable
                or not set(reusable)<=ids):raise ValueError('Reusable scopes differ from the reviewed physical evidence')
        self._validated_reusable=frozenset(reusable)
        return accepted,pending

    def poll(self):
        """Normal owner, outside write gates, only known all-OFF safe points."""
        app=self.app;l=app._native_ledger;now=self.clock();f=l.frame
        if (getattr(app,'mode',None)!='serial' or f is None or l.outputs_uncertain or not 0.<=now-f.observed_at<=3.
                or app.emergency.is_set() or app.pending_stops or app._stopping
                or app._mist.active or app._mist.deadline.off_required
                or not app.control_owned or not app.supervisor.armed or getattr(app.supervisor,'fault',None)
                or not all(r[-1] for r in f.channels)):return
        try:
            st=self.path.stat();signature=(st.st_mtime_ns,st.st_size)
            if signature!=self.signature:
                self.signature=signature  # Invalid unchanged files are not re-read each tick.
                doc,raw=self._read(self.path,self.MAX_ARTIFACT)
                scopes,bound=self._validate(doc,now)
                # Validate on temporary registries before any live replacement.
                from native_limits import NativeCeilingRegistry
                staged=[]
                for registry in self.registries:
                    trial=NativeCeilingRegistry(l,authority=app._native_context,
                        quantum_s=registry.quantum_s,timed_max_s=registry.timed_max_s)
                    for c in scopes:trial.register_native_certificate(c)
                    staged.append((registry,trial))
                # Disk hashing is bounded but may overlap a user Stop/context
                # change. Recheck ownership/current receipt before any import.
                current=l.frame;finished=self.clock()
                if (current is None or l.outputs_uncertain or not 0.<=finished-current.observed_at<=3.
                        or app.emergency.is_set() or app.pending_stops or app._stopping
                        or app._mist.active or app._mist.deadline.off_required
                        or not app.control_owned or not app.supervisor.armed or getattr(app.supervisor,'fault',None)
                        or not all(r[-1] for r in current.channels)
                        or doc['session_id']!=l.session_id or doc['run_id']!=(app.run or {}).get('id')
                        or doc['target_revision']!=(app.run or {}).get('target_revision',0)
                        or doc['stop_revision']!=app.stop_intent_revision
                        or app._native_context.profile is None or doc['profile_digest']!=app._native_context.profile[1]):
                    raise ValueError('Native qualification import superseded by Stop/context/output change')
                for registry,trial in staged:
                    registry.certificates=trial.certificates;registry.requires_attestation=True;registry.identity=trial.identity
                self.artifact=doc;self.bound=bound;self.revoked=set();self.signature=signature
                self.artifact_sha256=hashlib.sha256(raw).hexdigest().upper()
                for spec in doc['certificates']:self.seen_certificates[spec['certificate_id']]=digest(spec)
                self.status='scoped';self.reason='Reviewed artifact imported; live scope and fresh FD still required'
                enrolled={key:rec for key,rec in self.bank.items() if rec.get('automatic')}
                self.bank={c.certificate_id:dict(certificate=c,lease=c,family=self._profile_family(c),anchor=bound.get(c.certificate_id),
                    evidence_sha256=doc['evidence_sha256'],artifact_sha256=self.artifact_sha256,checked=set(),quarantined=False)
                    for c in scopes if c.certificate_id in self._validated_reusable and self._profile_family(c) is not None}
                self.bank.update(enrolled)
                self._receipt(dict(event='qualification_imported',at=now,artifact_sha256=self.artifact_sha256,
                    evidence_sha256=doc['evidence_sha256'],backup_sha256=BACKUP_SHA,
                    session_id=l.session_id,target_revision=doc['target_revision'],stop_revision=doc['stop_revision'],
                    certificate_ids=[c.certificate_id for c in scopes]))
        except FileNotFoundError:
            # No manual artifact is the ordinary state, and leaves automatic enrollment standing.
            if self.signature is not None or not any(rec.get('automatic') for rec in self.bank.values()):
                self.signature=None;self._clear('No reviewed qualification artifact')
        except (OSError,ValueError,TypeError,KeyError,AttributeError,RecursionError,NativeSafetyError) as exc:
            self._clear(str(exc))
        try:self.enrollment.poll(now)
        except (OSError,ValueError,TypeError,KeyError,AttributeError,IndexError,ArithmeticError,NativeSafetyError) as exc:
            self.enrollment.storage='Enrollment paused: '+str(exc)  # An optional compiler never touches existing scope.
        try:self._bank_poll(now)
        except (ValueError,TypeError,KeyError,AttributeError,IndexError) as exc:
            self._clear('Reusable scope check failed: '+str(exc))
        if now-self._last_status_at>=30.:
            self._last_status_at=now
            # Existing run metadata persistence owns durable I/O, not callbacks.
            if app.run is not None:
                app.run['native_qualification']=self.snapshot_status()
                app._metadata_dirty=True

    def _profile_family(self,c):
        """All verified settings for this pair except the target-following SP value."""
        a=self.app._native_context;setpoints=(self.app.run or {}).get('setpoints')
        ids=(1,2) if c.pair=='temperature' else (3,4)
        if a.profile is None or not isinstance(setpoints,(list,tuple)) or len(setpoints)!=4:return None
        rows=[]
        for index,decimals,sp,parameters in a.profile[2]:
            if index not in ids:continue
            if setpoints[index-1] is None:return None
            rows.append((index,decimals,round(sp-setpoints[index-1],6),[row for row in parameters if row[0]!='sp']))
        return digest(rows)

    def install_enrolled(self,c,anchor,evidence_sha256,now):
        """Bank entry for the next lease check. The usual live scope, FD and full price still apply."""
        family=self._profile_family(c)
        if family is None:return False
        self.bank[c.certificate_id]=dict(certificate=c,lease=c,family=family,anchor=anchor,evidence_sha256=evidence_sha256,
            artifact_sha256=None,checked=set(),quarantined=False,automatic=True)
        self._bank_next_at=float('-inf')
        self._receipt(dict(event='automatic_enrollment_compiled',at=now,certificate_id=c.certificate_id,evidence_sha256=evidence_sha256,
            classification='AUTOMATIC_NATIVE_ENROLLMENT_NOT_MANUAL_REVIEW',session_id=c.session_id,native_request_ids=list(c.native_request_ids),
            input_upper_s=c.input_upper_s,response_upper_per_s=c.response_upper_per_s,pending_upper=anchor[0].upper_at_snapshot if anchor else None))
        return True

    def quarantine_enrolled(self,certificate_id,now):
        rec=self.bank.get(certificate_id)
        if rec is None:return
        rec['quarantined']=True;self._revoke(rec['lease'],now);self._bank_next_at=float('-inf')
        self.reason='Automatic scope quarantined by a whole actual episode above its frozen bound: '+certificate_id

    def _bank_check(self,rec,now):
        """A closed backup issue moving PV past this scope's own whole bound quarantines it."""
        c=rec['certificate'];l=self.app._native_ledger;ch=channel(c.pair,c.direction)
        ids=(1,2) if c.pair=='temperature' else (3,4);window=c.delay_upper_s+c.tau_upper_s
        def mean(frame):return sum(frame.channels[i-1][1] for i in ids)/2.
        for r in l.issues:
            end=l.off_confirmations.get(r.permission_id)
            if (r.channel!=ch or r.permission_id in rec['checked'] or end is None or now<end+window
                    or r.source.split(':native:')[-1].split('~')[0]!=c.certificate_id):continue
            rec['checked'].add(r.permission_id)
            frames=[f for f in l.frames if r.issued_at<=f.observed_at<=end+window and all(f.channels[i-1][1] is not None for i in ids)]
            if not frames:continue
            moved=max(c.direction*(mean(f)-mean(frames[0])) for f in frames)
            used=sum(l.issue_actual[x.permission_id]+l.issue_possible[x.permission_id] for x in l.issues
                if x.channel==ch and x.issued_at<=end+window and l.off_confirmations.get(x.permission_id,float('inf'))>=r.issued_at)
            if moved>c.response_upper_per_s*(window+used)+.5:
                rec['quarantined']=True;self._revoke(rec['lease'],now)
                self.reason='Reusable scope quarantined by actual response beyond its bound: '+c.certificate_id

    def _bank_lease(self,rec,frame,now):
        """A new lease inside genuine scope; the evidence, IDs, times and carry are never rewritten.

        Heat and DRY keep the reviewed artifact's own pending anchor, so ALL later input stays charged
        against this certificate's input domain. Input outside it keeps the carry infinite. Only a
        newly reviewed artifact can anchor that again: never elapsed time, a known OFF or the reusable mark.
        """
        c=rec['certificate'];l=self.app._native_ledger;a=self.app._native_context
        if (rec['quarantined'] or c.session_id!=l.session_id or not c.validated_at<=now<c.expires_at
                or self._profile_family(c)!=rec['family']):return None
        ids=(1,2) if c.pair=='temperature' else (3,4)
        values=[frame.channels[i-1][1] for i in ids+(1,2)]
        if any(v is None for v in values):return None
        pv=(values[0]+values[1])/2.;temperature=(values[2]+values[3])/2.
        if not c.temperature_range[0]<=temperature<=c.temperature_range[1] or not c.pv_range[0]<=pv<=c.pv_range[1]:return None
        if c.pair=='temperature':
            humidity=[frame.channels[i][1] for i in (2,3)]
            if any(v is None for v in humidity) or not c.humidity_range[0]<=sum(humidity)/2.<=c.humidity_range[1]:return None
        anchor=None
        if c.pair=='temperature' or c.direction<0:
            anchor=rec['anchor']
            if not finite(self._carry_upper(c,anchor,now)):return None
        elif not finite(l.pending_positive_upper(now,include_open_future=False)):return None
        self._bank_serial+=1
        lease=replace(c,certificate_id=c.certificate_id+'~lease'+str(self._bank_serial),profile_digest=a.profile[1])
        if anchor:self.bound[lease.certificate_id]=anchor
        old=rec['lease'];rec['lease']=lease
        if '~lease' in old.certificate_id:self.bound.pop(old.certificate_id,None)
        self._receipt(dict(event='reusable_scope_leased',at=now,certificate_id=lease.certificate_id,original_certificate_id=c.certificate_id,
            evidence_sha256=rec['evidence_sha256'],original_request_ids=list(c.native_request_ids),validated_at=c.validated_at,expires_at=c.expires_at,
            pending_upper=self._carry_upper(c,anchor,now) if anchor else None,target_revision=(self.app.run or {}).get('target_revision',0),
            stop_revision=self.app.stop_intent_revision))
        return lease

    def _bank_poll(self,now):
        """Armed, known all-OFF idle only. Grants scope, never an ON: new issues still need fresh FD."""
        app=self.app;l=app._native_ledger;a=app._native_context
        current=self.registries[0].certificates if self.registries else ()
        orphan=any(c.certificate_id.startswith('enroll-') and c.certificate_id.split('~')[0] not in self.bank for c in current)
        if (not self.bank and not orphan) or now<self._bank_next_at or a.profile is None:return
        self._bank_next_at=now+5.
        for rec in self.bank.values():self._bank_check(rec,now)
        leases=[];changed=issued=False
        for rec in self.bank.values():
            old=rec['lease']
            if (not rec['quarantined'] and old in current and self.context_valid(old,now)
                    and finite(self.pending_upper(old,now))):
                leases.append(old);continue
            new=self._bank_lease(rec,l.frame,now)
            if new is not None:leases.append(new);changed=issued=True
            elif old in current:changed=True
        if not changed and not orphan:return
        # A manual non-reusable scope stays only while its own artifact context still holds.
        others=tuple(c for c in current if c.certificate_id.split('~')[0] not in self.bank
            and not c.certificate_id.startswith('enroll-') and self.context_valid(c,now))
        if issued:
            run=app.run or {};automatic=any(rec.get('automatic') for rec in self.bank.values())
            self.artifact=dict(self.artifact or {},session_id=l.session_id,run_id=run.get('id'),
                target_revision=run.get('target_revision',0),stop_revision=app.stop_intent_revision,bank_lease=True,automatic_enrollment=automatic)
            self.status='scoped';self.reason=('Automatic native enrollment scope leased; method pending root review; live scope and fresh FD still required'
                if automatic else 'Reusable reviewed scope leased for this run; live scope and fresh FD still required')
        for c in current:
            if c not in leases and c not in others:self._revoke(c,now)
        # Lease IDs are never reused, so replaced ones need no lasting entry in run metadata.
        if issued:self.revoked={key for key in self.revoked if '~lease' not in key}
        for registry in self.registries:
            registry.certificates=tuple(leases)+others;registry.requires_attestation=bool(leases or others)
            registry.identity=tuple(c.certificate_id for c in tuple(leases)+others)

    def _base_context_valid(self,c,now):
        app=self.app;doc=self.artifact
        return bool(doc and c.certificate_id not in self.revoked
            and not app.emergency.is_set() and not app.pending_stops and not app._stopping
            and app.control_owned and app.supervisor.armed and not getattr(app.supervisor,'fault',None)
            and not app._native_ledger.outputs_uncertain
            and app._native_context.session_id==app._native_ledger.session_id
            and doc['session_id']==app._native_ledger.session_id and doc['run_id']==(app.run or {}).get('id')
            and doc['target_revision']==(app.run or {}).get('target_revision',0)
            and doc['stop_revision']==app.stop_intent_revision and now<c.expires_at)

    def context_valid(self,c,now):
        # Preservation during a real full-profile refresh is NOT authority.
        a=self.app._native_context
        return bool(self._owned_refresh is None and self._base_context_valid(c,now)
            and a.profile is not None and c.profile_digest==a.profile[1])

    def begin_owned_refresh(self,request):
        """Called ONLY by owned-idle refresh while both native gates are held."""
        app=self.app;a=app._native_context;l=app._native_ledger;f=l.frame
        if self._owned_refresh is not None:raise NativeSafetyError('Native refresh already owns preservation')
        if a.profile is None or not self.artifact:return
        if (request.session_id!=a.session_id or request.session_id!=l.session_id
                or request.run_id!=(app.run or {}).get('id')
                or request.target_revision!=(app.run or {}).get('target_revision',0)
                or request.stop_revision!=app.stop_intent_revision
                or app.emergency.is_set() or app.pending_stops or app._stopping
                or not app.control_owned or not app.supervisor.armed or getattr(app.supervisor,'fault',None)
                or l.outputs_uncertain or f is None or not all(r[-1] for r in f.channels)):
            return  # No preservation authority; ordinary refresh may still fail/verify normally.
        self._owned_refresh=OwnedRefreshPreservation(request.request_id,a.session_id,request.run_id,
            request.target_revision,request.stop_revision,a.profile[1],a.revision+1,self.clock())

    def _refresh_preserves(self,c,frame):
        m=self._owned_refresh;app=self.app;a=app._native_context
        if (m is None or not self._base_context_valid(c,frame.observed_at)
                or c.profile_digest!=m.profile_digest or c.session_id!=m.session_id
                or a.session_id!=m.session_id or app._mist.active or app._mist.deadline.off_required
                or not all(row[-1] for row in frame.channels)):
            return False
        # Expected absence OR actual freshly verified same-profile completion
        # before the existing _accept callback. No other invalidation can pass.
        return bool(a.profile is None and a.reason=='owned_idle_refresh' and a.revision==m.invalidated_revision
            or a.profile is not None and a.reason is None and a.revision==m.invalidated_revision+1
            and a.profile[1]==m.profile_digest and a.profile[0]>=m.started_at)

    def finish_owned_refresh(self,request,token):
        m=self._owned_refresh
        if m is None:return
        self._owned_refresh=None
        app=self.app;a=app._native_context;now=self.clock()
        success=bool(request.request_id==m.request_id and request.session_id==m.session_id
            and a.session_id==m.session_id and (app.run or {}).get('id')==m.run_id
            and (app.run or {}).get('target_revision',0)==m.target_revision
            and app.stop_intent_revision==m.stop_revision
            and a.profile is not None and a.profile[1]==m.profile_digest
            and a.profile[0]>=m.started_at and a.revision==m.invalidated_revision+1
            and a.matches(token,now) and not app.emergency.is_set()
            and not app.pending_stops and not app._stopping)
        for registry in self.registries:
            for c in registry.certificates:
                if not success or not self.context_valid(c,now):self._revoke(c,now)
        # Same immutable certificate/validation/expiry; never restore revoked
        # evidence or renew a model timestamp. Scope checks run even on finalFE.
        if success and app._native_ledger.frame is not None:self.note_frame(app._native_ledger.frame)

    def note_frame(self,frame):
        """Data-only native receipt hook. Scope loss never auto-revives proof."""
        if not self.artifact:return
        certificates={c.certificate_id:c for r in self.registries for c in r.certificates}
        for key,c in certificates.items():
            if not self.context_valid(c,frame.observed_at) and not self._refresh_preserves(c,frame):
                self._revoke(c,frame.observed_at);continue
            ids=(1,2) if c.pair=='temperature' else (3,4)
            values=[frame.channels[i-1][1] for i in ids+(1,2)]
            if any(v is None for v in values):self._revoke(c,frame.observed_at);continue
            pv=(values[0]+values[1])/2.;t=(values[2]+values[3])/2.
            if not c.temperature_range[0]<=t<=c.temperature_range[1] or not c.pv_range[0]<=pv<=c.pv_range[1]:
                self._revoke(c,frame.observed_at)
            if c.pair=='temperature':
                h=[frame.channels[i][1] for i in (2,3)]
                if any(v is None for v in h) or not c.humidity_range[0]<=(h[0]+h[1])/2.<=c.humidity_range[1]:
                    self._revoke(c,frame.observed_at)
            ch=channel(c.pair,c.direction);row=frame.channels[ch-1]
            if not row[-1] and row[3]>0. and (row[3]!=100. or self.app._native_ledger.dispatched_open_issue(ch) is None):
                self._revoke(c,frame.observed_at)

    def timing_reserve(self,c,now,*,active=False,fallback=1.5):
        """Optional engineering timing support, NOT gain/physical assurance.

        Only native natural-deadline receipts in this exact declared scope.
        Native first-positive is authoritative; a legacy model clock is never
        used. Every actual/possible second remains in the native ledger.
        """
        if c.timing_policy!='native-receipt-max8-v1' or not self.context_valid(c,now):return fallback
        if c.certificate_id.startswith('enroll-'):return self.enrollment.timing_reserve(c,active=active,fallback=fallback)
        l=self.app._native_ledger;rows=[]
        for r in l.issues:
            if (r.session_id!=c.session_id or r.channel!=4 or r.mode!=c.mode or r.execution_context!=c.context
                    or r.target_revision!=l.target_revision or r.stop_revision!=l.stop_revision
                    or not finite(r.nominal_s) or not c.minimum_s<=r.nominal_s<=c.maximum_s
                    or len(r.token_binding)!=3 or r.token_binding[2]!=c.profile_digest):continue
            raw=l.completed_timing_receipts.get(r.permission_id)
            first=l.issue_first_positive.get(r.permission_id);end=l.off_confirmations.get(r.permission_id)
            if raw is None or first is None or end is None or end>now or l.issue_actual.get(r.permission_id,0.)<=0.:continue
            receipt=dict(raw)
            if (receipt.get('kind') not in ('mist_deadline_completion','mist_bounded_deadline_completion')
                    or receipt.get('requested_s')!=r.nominal_s or tuple(receipt.get('context',()))!=c.context
                    or receipt.get('enable_at')!=l.enable_returns.get(r.permission_id)
                    or not all(finite(receipt.get(k)) for k in ('deadline_at','off_dispatch_at','confirmed_off_at'))
                    or receipt['off_dispatch_at']<max(receipt['deadline_at'],first+r.nominal_s)
                    or receipt['confirmed_off_at']<end):continue
            frames=[f for f in l.frames if r.issued_at<=f.observed_at<=end]
            if not frames or frames[0].observed_at>first or frames[-1].observed_at<end:continue
            if any(any(f.channels[i][1] is None for i in range(4)) or
                    not c.temperature_range[0]<=(f.channels[0][1]+f.channels[1][1])/2.<=c.temperature_range[1] or
                    not c.pv_range[0]<=(f.channels[2][1]+f.channels[3][1])/2.<=c.pv_range[1] for f in frames):continue
            onset=l.issue_possible[r.permission_id]
            off=max(0.,receipt['confirmed_off_at']-first-r.nominal_s)
            rows.append((end,onset,off))
        rows.sort()
        if len(rows)<3:return fallback
        recent=rows[-8:]
        return max(row[2] if active else row[1]+row[2] for row in recent)

    def pending_upper(self,c,now,*,include_open_future=False):
        """Snapshot future bound plus ALL newer actual/possible/future input."""
        if not self.context_valid(c,now):return float('inf')
        l=self.app._native_ledger
        if c.pair=='humidity' and c.direction>0:return l.pending_positive_upper(now,include_open_future=include_open_future)
        return self._carry_upper(c,self.bound.get(c.certificate_id),now,include_open_future)

    def _carry_upper(self,c,entry,now,include_open_future=False):
        """The reviewed anchor's own decay plus ALL newer input; unsupported input stays infinite."""
        l=self.app._native_ledger
        if entry is None or l.outputs_uncertain:return float('inf')
        pe,covered_ids=entry
        result=pe.upper_at_snapshot*math.exp(-max(0.,now-pe.snapshot_at-pe.delay_s)/pe.tau_s)
        ch=channel(c.pair,c.direction)
        for r in l.issues:
            if r.channel!=ch or r.permission_id in covered_ids:continue
            if r.session_id!=l.session_id or r.mode!=c.mode or r.execution_context!=c.context:return float('inf')
            used=l.issue_actual[r.permission_id]+l.issue_possible[r.permission_id]
            if used>c.input_upper_s:return float('inf')
            end=l.off_confirmations.get(r.permission_id)
            if end is None:
                if r.exposure_upper_s is None:
                    if include_open_future:return float('inf')
                    exposure=used
                else:exposure=max(used,r.exposure_upper_s) if include_open_future else used
                result+=c.response_upper_per_s*exposure
            else:
                result+=c.response_upper_per_s*used*math.exp(-max(0.,now-end-c.delay_upper_s)/c.tau_upper_s)
        return result

    def snapshot_status(self):
        app=self.app;l=app._native_ledger;a=app._native_context;f=l.frame
        anchor=None
        if f and all(r[-1] for r in f.channels):
            # An old-session issue never gets native OFF proof: no anchor, not a fault.
            try:anchor=dict(snapshot_at=f.observed_at,snapshot_sequence=f.sequence,
                prefix_sha256=prefix_digest(l,f.observed_at))
            except ValueError:pass
        requests=[]
        for r in l.issues[-128:]:
            requests.append(dict(id=r.permission_id,channel=r.channel,nominal_s=r.nominal_s,
                mode=r.mode,context=r.execution_context,source_sha256=r.source_sha256,
                first_positive_at=l.issue_first_positive.get(r.permission_id),off_at=l.off_confirmations.get(r.permission_id),
                actual_positive_s=l.issue_actual[r.permission_id],possible_s=l.issue_possible[r.permission_id],
                natural_timing_complete=r.permission_id in l.completed_timing_receipts))
        return dict(schema=SCHEMA,status=self.status,reason=self.reason,session_id=l.session_id,
            artifact_sha256=self.artifact_sha256,
            evidence_sha256=self.artifact.get('evidence_sha256') if self.artifact else None,
            profile_digest=a.profile[1] if a.profile else None,run_id=(app.run or {}).get('id'),
            target_revision=(app.run or {}).get('target_revision',0),stop_revision=app.stop_intent_revision,
            backup_sha256=BACKUP_SHA,parent_host_handoff_sha256=PARENT_HOST,
            anchor=anchor,
            requests=requests,revoked=sorted(self.revoked),enrollment=self.enrollment.status(),
            reusable_scopes=[dict(certificate_id=key,lease=rec['lease'].certificate_id,quarantined=rec['quarantined'],
                session_id=rec['certificate'].session_id,original_request_ids=list(rec['certificate'].native_request_ids),
                validated_at=rec['certificate'].validated_at,expires_at=rec['certificate'].expires_at) for key,rec in self.bank.items()],
            note='Native provenance only, NOT a certificate, gain, zero pending, wall temperature or physical PASS')
