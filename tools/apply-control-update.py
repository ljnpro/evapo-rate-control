"""Validate and atomically publish a trusted local feedback update, without device I/O.

Example: python tools/apply-control-update.py app/control.py --check-only
Only the running application may commit migrated feedback state or command outputs.
"""
from __future__ import annotations
import argparse,ast,hashlib,json,sys,time
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'app'))
from control_update import load_candidate, MAX_MODULE_BYTES

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source',type=Path)
    parser.add_argument('--check-only',action='store_true')
    parser.add_argument('--wait',type=float,default=10.)
    args=parser.parse_args()
    if not 0 <= args.wait <= 60:
        raise ValueError('--wait must be between 0 and 60 seconds')
    source=args.source.resolve(strict=True).read_bytes()
    if len(source)>MAX_MODULE_BYTES:
        raise ValueError(f'Feedback module exceeds {MAX_MODULE_BYTES // 1024} KiB')
    declarations={target.id:ast.literal_eval(node.value) for node in ast.parse(source).body
                  if isinstance(node,ast.Assign) for target in node.targets
                  if isinstance(target,ast.Name) and target.id in ('ALGORITHM_VERSION','CONTROL_STATE_SCHEMA')}
    version=declarations['ALGORITHM_VERSION']
    if not isinstance(version,str) or not version or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-' for c in version):
        raise ValueError('Algorithm version must be a plain identifier')
    digest=hashlib.sha256(source).hexdigest()
    request_id=f'{version}-{digest[:12]}'
    destination=ROOT/'analysis/control-updates'/f'{request_id}.py'
    destination.parent.mkdir(parents=True,exist_ok=True)
    if destination.exists():
        if destination.read_bytes()!=source:
            raise ValueError('An immutable candidate path already contains different bytes')
    else:
        destination.write_bytes(source)
    request=dict(schema=1,request_id=request_id,module_path=str(destination),sha256=digest,
                 algorithm_version=version,state_schema=declarations['CONTROL_STATE_SCHEMA'])
    data=ROOT/'data/runs'
    # Pure default/active probes; application separately validates staged live state.
    load_candidate(request,data)
    if args.check_only:
        print(json.dumps(dict(status='validated',published=False,max_module_bytes=MAX_MODULE_BYTES,request=request)))
        return 0
    temporary=data/f'.control-update-{time.time_ns()}.tmp'
    temporary.write_text(json.dumps(request,indent=2)+'\n',encoding='utf-8')
    temporary.replace(data/'control-update.json')
    deadline=time.monotonic()+args.wait
    while time.monotonic()<deadline:
        try:
            result=json.loads((data/'control-update-result.json').read_text(encoding='utf-8-sig'))
            if result.get('request_id')==request_id:
                print(json.dumps(result))
                return 0 if result.get('status')=='applied' else 2
        except (OSError,ValueError):
            pass
        time.sleep(.2)
    print(json.dumps(dict(status='published_pending',request=request,
                          note='The existing algorithm continues until the application accepts the update.')))
    return 0

if __name__=='__main__':
    try:
        raise SystemExit(main())
    except Exception as error:
        print(json.dumps(dict(status='not_published',error=str(error))),file=sys.stderr)
        raise SystemExit(2)
