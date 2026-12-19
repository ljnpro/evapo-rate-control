"""Native-owned pending price complement, never a physical response estimate.

Actual time/fraction coverage and admission-price lineage are independent.
Only additive unknown terms already charged by the original planner may pay
for a native required bound. Known/NET/shared process terms provide no such
credit. Lifetime observations, permissions and costs are never rewritten.
"""
import math
from native_ledger import NativeSafetyError


def _finite(v):
    return isinstance(v,(float,int)) and not isinstance(v,bool) and math.isfinite(v)


def _uncovered(a,b,p,coverage):
    marks=sorted({a,b}|{max(a,min(b,x)) for row in coverage for x in row[:2]})
    for left,right in zip(marks,marks[1:]):
        represented=max((power for start,end,power in coverage if start<=left and right<=end),default=0.)
        missing=max(0.,p-represented)
        if missing>0.:yield left,right,missing


class NativeInputPartition:
    def __init__(self,ledger):self.ledger=ledger

    def snapshot(self,now,facade=None):
        l=self.ledger
        if not _finite(now) or not l.initialized or l.outputs_uncertain:
            raise NativeSafetyError('External pending requires initialized known native history')
        coverage=facade.represented_positive_intervals(now) if facade is not None else ()
        if (not isinstance(coverage,tuple) or len(coverage)>4096
                or any(not isinstance(row,tuple) or len(row)!=3 or not all(_finite(v) for v in row)
                    or row[0]>row[1] or not 0.<=row[2]<=1. for row in coverage)):
            raise NativeSafetyError('Malformed original input accounting coverage')
        with l._lock:
            pieces=tuple(l.pending_segments);issues={r.permission_id:r for r in l.issues}
            factor=math.exp(-(now-l.pending_carry_at)/90.) if l.pending_carry_at is not None else 1.
            carry=sum(value*factor for value in l.pending_carry.values())
            inherited=l.inherited_pending_upper*math.exp(-max(0.,now-l.inherited_at-90.)/90.)
        # Older than900s: original history is no longer available to subtract.
        # Keep the exact surviving native exponential carry, not zero.
        external=inherited+carry;grouped={};missing=[]
        for a,b,p,g,key,kind in pieces:
            issue=issues.get(key)
            reviewed=bool(issue and issue.source=='primary:reviewed-primary-policy'
                and facade is not None and facade.reviewed_policy_active)
            if reviewed:
                if kind=='possible':
                    # Original healthy policy owns its actual request/timing
                    # semantics. The possible interval is retained in native
                    # fallback pending, not invented as extra observed energy.
                    continue
                if kind=='actual':
                    for left,right,power in _uncovered(a,b,p,coverage):
                        external+=g*power*l._arrival_remainder(left,right,now)
                        missing.append((left,right))
                    continue
            bucket=grouped.setdefault((key,kind),dict(required=0.,intervals=[]))
            bucket['required']+=g*p*l._arrival_remainder(a,b,now)
            bucket['intervals'].append((a,b,p))
            if kind=='actual':missing.extend((x,y) for x,y,power in _uncovered(a,b,p,coverage))
        for (key,kind),bucket in grouped.items():
            queries=tuple(sorted(bucket['intervals']))
            contributions=(facade.represented_pending_upper(now,queries,possible=kind=='possible')
                if facade is not None else tuple(0. for row in queries))
            if (not isinstance(contributions,tuple) or len(contributions)!=len(queries)
                    or any(not _finite(v) or v<0. for v in contributions)):
                raise NativeSafetyError('Invalid additive original pending accounting')
            paid=sum(contributions)
            external+=max(0.,bucket['required']-paid)
        if not _finite(external) or external<0.:
            raise NativeSafetyError('Invalid native external pending complement')
        span=(min(a for a,b in missing),max(b for a,b in missing)) if missing else None
        return dict(external_pending_upper=external,unrepresented_positive_span=span,
            attribution='additive unknown only; known/NET/shared pools cannot pay native16')
