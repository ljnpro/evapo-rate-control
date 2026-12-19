"""Read-only controller proof after the native app exits; never issues register writes."""
from pathlib import Path
import argparse,csv,io,json,subprocess,sys,time
from datetime import datetime,timezone
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'app'));sys.path.insert(0,str(ROOT/'app/vendor'))
from protocol import SerialController
from timebase import eastern_iso
p=argparse.ArgumentParser();p.add_argument('--port',required=True);p.add_argument('--output',required=True);p.add_argument('--samples',type=int,default=3);a=p.parse_args()
if not 1<=a.samples<=10:p.error('samples must be1-10')
processes=subprocess.run(['tasklist','/FI','IMAGENAME eq KCM-Control.exe','/FO','CSV','/NH'],capture_output=True,check=True)
if b'kcm-control.exe' in processes.stdout.lower():raise SystemExit('Refusing COM access while a native control app is running')
class ReadOnlyController(SerialController):
 def _write(self,*args,**kwargs):raise RuntimeError('Register writes are forbidden in this tool')
 def set_output_disabled(self,*args,**kwargs):raise RuntimeError('Output commands are forbidden in this tool')
 def set_setpoint(self,*args,**kwargs):raise RuntimeError('Setpoint writes are forbidden in this tool')
 def set_hysteresis(self,*args,**kwargs):raise RuntimeError('Hysteresis writes are forbidden in this tool')
 def _exchange(self,request):
  if len(request)>1 and request[1]==6:raise RuntimeError('FC06 blocked by read-only proof')
  frame=super()._exchange(request);self.read_frames+=1;return frame
c=ReadOnlyController(a.port,9600,1);c.read_frames=0
r={'created_utc':datetime.now(timezone.utc).isoformat(),'native_process_count':0,'port':a.port,'baudrate':9600,'address':1,'read_only':True,'samples':[]}
try:
 c.connect()
 for i in range(a.samples):
  channels=c.read_snapshot();stamp=datetime.now(timezone.utc).isoformat()
  r['samples'].append({'timestamp':stamp,'timestamp_eastern':eastern_iso(stamp),'channels':channels})
  if i+1<a.samples:time.sleep(.3)
 r['all_four_disabled']=all(len(s['channels'])==4 and all(x['output_disabled'] is True for x in s['channels']) for s in r['samples'])
 r['all_four_report_zero_output']=all(float(x['output'])==0 for s in r['samples'] for x in s['channels'])
 r['register_write_commands']=0;r['read_frames']=c.read_frames
except Exception as e:
 r['error']=str(e);raise
finally:
 c.close();q=Path(a.output).resolve();q.parent.mkdir(parents=True,exist_ok=True);q.write_text(json.dumps(r,indent=2)+'\n',encoding='utf-8')
print(json.dumps({k:v for k,v in r.items() if k!='samples'}));print(json.dumps({'last_channels':[{'id':x['id'],'disabled':x['output_disabled'],'output':x['output'],'pv':x['pv'],'sp':x['sp']} for x in r['samples'][-1]['channels']]}))
if not r['all_four_disabled'] or not r['all_four_report_zero_output']:raise SystemExit(2)
