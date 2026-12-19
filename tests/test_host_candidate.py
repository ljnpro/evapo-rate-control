"""Offline real-method checks; no Qt application, serial handle or native launch."""
import ast
import copy
import dataclasses
import importlib.util
import json
import logging
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
HOST = HERE.parent
sys.path.insert(0, str(HOST / "app"))
from native_context import NativeContextAuthority
from control_commands import TargetCommandInbox, TargetCommandError, atomic_json, utc_now, validate_command


def channels():
    return [dict(id=i, decimals=1, pv=30. if i < 3 else 50., sp=35. if i < 3 else 55.,
        output=0., output_disabled=True,
        parameters=dict(hy=.1 if i < 3 else .2, sp=35. if i < 3 else 55., psl=0., psh=100., hc=1, p=10.)) for i in range(1, 5)]


class AttestationTests(unittest.TestCase):
    def test_fresh_full_profile_required_not_replaced_by_FE(self):
        a=NativeContextAuthority();c=channels()
        self.assertIsNone(a.snapshot(c, 10.))
        a.opened();a.verified(c, 10., parameters_received_at=10.)
        t=a.snapshot(c, 11., target_revision=4)
        self.assertEqual(t.target_revision,4);self.assertFalse(t.device_identity_is_unique)
        self.assertEqual(t.profile_verified_at,10.);self.assertEqual(t.expires_at,13.)
        self.assertIsNone(a.snapshot(c,13.01))
        with self.assertRaises(dataclasses.FrozenInstanceError):t.revision=7
        self.assertEqual(copy.deepcopy(t),t)

    def test_new_handle_profile_change_stop_and_incomplete_facts_revoke(self):
        a=NativeContextAuthority();c=channels();a.opened();a.verified(c,0.,parameters_received_at=0.)
        old=a.snapshot(c,1.);self.assertIsNone(a.snapshot(c,1.,stopped=True))
        changed=copy.deepcopy(c);changed[3]['sp']=90.
        self.assertIsNone(a.snapshot(changed,1.));self.assertIsNone(a.snapshot(c,1.))
        a.verified(c,1.,parameters_received_at=1.);a.invalidate('stop');self.assertIsNone(a.snapshot(c,1.))
        a.opened();self.assertNotEqual(a.session_id,old.session_id)
        bad=copy.deepcopy(c);bad[3]['pv']=float('nan')
        a.verified(bad,2.,parameters_received_at=2.);self.assertIsNone(a.snapshot(c,2.))
        a.verified(c,2.,parameters_received_at=2.);self.assertIsNotNone(a.snapshot(c,2.))
        self.assertEqual(old.profile_verified_at,0.)


class NativeIntegrationTests(unittest.TestCase):
    def test_real_dashboard_fake_controller_profile_apply_and_stop_lifecycle(self):
        # Import real candidate Dashboard/interlock with frozen test-only pure
        # control and bundled pyserial dependency. Factory ALWAYS returns the
        # in-memory SimulationController; COM99 is merely a test label.
        root=HOST.parents[2]
        sys.path.insert(0,str(HOST/'dependencies'))
        sys.path.insert(0,str(root/'app/vendor'))
        from server import Dashboard, SimulationController
        calls=[]
        class TimestampSim(SimulationController):
            def read_parameters(self):
                result=super().read_parameters();self.last_parameters_received_at=__import__('time').monotonic();return result
            def read_snapshot(self):
                result=super().read_snapshot();self.last_snapshot_received_at=__import__('time').monotonic()
                observer=getattr(self,'native_readback_observer',None)
                if callable(observer):observer(result,self.last_snapshot_received_at)
                return result
        def factory(*args,**kwargs):calls.append((args,kwargs));return TimestampSim()
        with tempfile.TemporaryDirectory(dir=HERE) as directory:
            app=Dashboard(Path(directory)/'runs',factory=factory)
            try:
                app.connect(dict(mode='serial',port='COM99',baudrate=9600,address=1))
                self.assertEqual(len(calls),1)
                self.assertIsNone(app._native_context.profile)
                app.start(dict(setpoints=[30.,30.,None,None],control_mode='hold',control_engine='software'))
                app.poll_once()
                self.assertIsNone(app.supervisor.fault)
                self.assertFalse(app.emergency.is_set())
                control=app.supervisor.pairs[0].control
                token=control.native_context_attestation
                self.assertIsNotNone(token);self.assertFalse(token.device_identity_is_unique)
                with self.assertRaises(ValueError):app.update_targets(dict(setpoints=['bad',30.,None,None]))
                self.assertIsNone(control.native_context_attestation)
                self.assertIsNone(app._native_context.profile)
                # A rejected edit did not stop the existing recording.
                self.assertTrue(app.recording);self.assertFalse(app.emergency.is_set())
                app._native_context.verified(app.channels,__import__('time').monotonic(), parameters_received_at=app.controller.last_parameters_received_at)
                app.poll_once();self.assertIsNotNone(control.native_context_attestation)
                app.latch_stop(False)
                self.assertIsNone(control.native_context_attestation)
                self.assertIsNone(app._native_context.profile)
            finally:app.close()


class Gate:
    def __init__(self):self.depth=0
    def __enter__(self):self.depth+=1;return self
    def __exit__(self,*args):self.depth-=1


class FakeDashboard:
    def __init__(self, directory, *, fail_off=False, fail_save=False, warning=None, fail_receipt=False):
        self.directory=Path(directory);self.lock=threading.RLock();self.operations=Gate()
        self.emergency=threading.Event();self.done=threading.Event()
        self.pending_stops=0;self._stopping=0;self.stop_intent_revision=3
        self.run=dict(id='20261101-010101-abcdef',target_revision=4,setpoints=[30.,30.,50.,50.])
        self.recording=True;self.control_owned=True;self.connected=True
        self.stop_confirmed=False;self.readback_verified=True
        self.profile_restore_warning=warning;self.normal_quit_handler=None
        self.fail_off=fail_off;self.fail_save=fail_save;self.stop_calls=0;self.close_calls=0
        self.events=[];self.saved=[]
        def writer(path,value):
            if fail_receipt and Path(path).parent.name=='receipts':raise OSError('locked receipt')
            atomic_json(path,value)
        self.target_commands=TargetCommandInbox(self.directory,write_json=writer)
        self.target_commands.receipts.mkdir(parents=True)
    def event(self,*args):self.events.append(args)
    def _run_directory(self,run_id):return self.directory/run_id
    def latch_stop(self,emergency=False):self.emergency.set();self.stop_intent_revision+=1
    def stop(self,emergency=False):
        self.stop_calls+=1;self.latch_stop(emergency)
        self.stop_confirmed=not self.fail_off
        if self.stop_confirmed:self.recording=False;self.control_owned=False
    def ensure_run_saved(self,run_id):
        if self.fail_save:raise OSError('storage unavailable')
        self.saved.append(run_id)
    def close(self):
        self.close_calls+=1;self.connected=False;self.done.set()


def close_harness(dashboard):
    # Compile ONLY these exact candidate method bodies. No Qt/server import or
    # application execution occurs; decorators alone are removed for the harness.
    source=ast.parse((HOST/'app/native.py').read_text(encoding='utf8'))
    backend=next(n for n in source.body if isinstance(n,ast.ClassDef) and n.name=='Backend')
    names={'_request_command_quit','_finish_command_close','_close_sequence','_finish'}
    methods=[copy.deepcopy(n) for n in backend.body if isinstance(n,ast.FunctionDef) and n.name in names]
    for node in methods:node.decorator_list=[]
    cls=ast.ClassDef(name='CloseHarness',bases=[],keywords=[],body=methods,decorator_list=[])
    module=ast.fix_missing_locations(ast.Module(body=[cls],type_ignores=[]))
    ns={'logging':logging};exec(compile(module,str(HOST/'app/native.py'),'exec'),ns)
    h=ns['CloseHarness']();h.dashboard=dashboard;h._command_quit=None
    h._closing=h._closed=h._close_prompt_open=False
    h.busyChanged=type('Signal',(),{'emit':lambda self:None})()
    h.warning_messages=[];h.exit_events=[];h._active=1
    h.warningNotice=type('Signal',(),{'emit':lambda obj,msg:h.warning_messages.append(msg)})()
    h.closeReady=type('Signal',(),{'emit':lambda obj:h.exit_events.append('exit')})()
    h._timer=h._reconnect_timer=type('Timer',(),{'stop':lambda obj:None})()
    h.refresh_state=lambda:None
    h.calls=[]
    def submit(*args,**kwargs):
        if dashboard.operations.depth:raise AssertionError('Native close under operations gate')
        h.calls.append((args,kwargs))
    h._submit=submit
    return h


def quit_command(d):
    return dict(schema=1,command_id='quit-unique',action='quit',created_at=utc_now(),
        instance_id=d.target_commands.instance_id,expected_stop_intent_revision=d.stop_intent_revision,
        run_id=d.run['id'],expected_target_revision=d.run['target_revision'])


class QuitTests(unittest.TestCase):
    def temporary(self):
        t=tempfile.TemporaryDirectory(dir=HERE);self.addCleanup(t.cleanup);return t.name
    def test_queue_has_no_hardware_action_and_owner_rechecks_stop_race(self):
        d=FakeDashboard(self.temporary());queued=[];d.normal_quit_handler=queued.append
        command=quit_command(d);validate_command(command)
        with d.operations:result=d.target_commands._lifecycle(d,command)
        self.assertEqual(result['status'],'queued');self.assertEqual(d.stop_calls,0)
        h=close_harness(d);d.latch_stop();h._request_command_quit(queued[0])
        self.assertFalse(h.calls);self.assertEqual(d.stop_calls,0)
        receipt=json.loads((d.target_commands.receipts/'quit-unique.json').read_text())
        self.assertEqual(receipt['status'],'rejected');self.assertTrue(d.emergency.is_set())
    def test_success_reuses_normal_stop_save_and_ack_before_close(self):
        d=FakeDashboard(self.temporary());h=close_harness(d);command=quit_command(d)
        h._request_command_quit(command)
        self.assertTrue(d.emergency.is_set());self.assertEqual(h.calls[0][1],dict(urgent=True))
        original_close=d.close
        def close():
            receipt=json.loads((d.target_commands.receipts/'quit-unique.json').read_text())
            self.assertEqual(receipt['status'],'applied');self.assertTrue(receipt['stop_locked'])
            original_close()
        d.close=close;result=h._close_sequence()
        self.assertTrue(result['confirmed']);self.assertTrue(result['saved'])
        self.assertEqual(d.close_calls,1);self.assertTrue(d.saved);self.assertTrue(d.emergency.is_set())
    def test_unconfirmed_off_unsaved_restore_and_receipt_failure_keep_open(self):
        for options in (dict(fail_off=True),dict(fail_save=True),dict(warning='restore incomplete'),dict(fail_receipt=True)):
            with self.subTest(options=options):
                d=FakeDashboard(self.temporary(),**options);h=close_harness(d)
                h._command_quit=quit_command(d);result=h._close_sequence()
                self.assertEqual(d.close_calls,0);self.assertTrue(d.emergency.is_set())
                self.assertIsNone(h._command_quit)
                if options.get('fail_receipt'):self.assertFalse(result['receipt_saved'])
    def test_quit_guards_instance_run_target_stop_and_native_capability(self):
        d=FakeDashboard(self.temporary());command=quit_command(d)
        for key,value in [('instance_id','a'*32),('run_id',None),('expected_target_revision',5),('expected_stop_intent_revision',2)]:
            bad=dict(command,**{key:value})
            with self.subTest(key=key),self.assertRaises(TargetCommandError):d.target_commands.guard_quit(d,bad)
        expired=dict(command,created_at='2000-01-01T00:00:00+00:00')
        with self.assertRaises(TargetCommandError):d.target_commands.guard_quit(d,expired)
        d.target_commands.publish_status(d)
        state=json.loads(d.target_commands.status_path.read_text())
        self.assertNotIn('quit',state['supported_actions'])
    def test_real_native_finish_emits_exit_only_after_success_not_receipt_failure(self):
        d=FakeDashboard(self.temporary());h=close_harness(d)
        h._finish('close',dict(confirmed=True,saved=True,receipt_saved=False),'')
        self.assertFalse(h._closed);self.assertFalse(h.exit_events)
        self.assertTrue(h.warning_messages)
        h._finish('close',dict(confirmed=True,saved=True),'')
        self.assertTrue(h._closed);self.assertEqual(h.exit_events,['exit'])
    def test_existing_stop_calls_existing_stop_once_and_reports_save_pending(self):
        for fail_save in (False,True):
            d=FakeDashboard(self.temporary(),fail_save=fail_save)
            command=dict(quit_command(d),action='stop')
            command.pop('expected_target_revision');command.pop('expected_stop_intent_revision')
            result=d.target_commands._lifecycle(d,command)
            self.assertEqual(d.stop_calls,1);self.assertTrue(d.emergency.is_set())
            self.assertEqual(result['outcome']['recording_saved'],not fail_save)
            self.assertEqual(result['status'],'rejected' if fail_save else 'applied')


class CliTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec=importlib.util.spec_from_file_location('candidate_cli',HOST/'tools/control-targets.py')
        cls.cli=importlib.util.module_from_spec(spec);spec.loader.exec_module(cls.cli)
    def test_quit_is_guarded_no_target_and_never_opens_serial(self):
        cli=self.cli
        with tempfile.TemporaryDirectory(dir=HERE) as directory:
            d=FakeDashboard(directory);status=dict(interface_available=True,supported_actions=['quit'],
                instance_id=d.target_commands.instance_id,run_id=d.run['id'],target_revision=4,stop_intent_revision=3)
            with patch.object(cli,'read_status',return_value=status),patch.object(cli,'receipt_for',return_value={'ok':True,'status':'applied'}):
                result=cli.submit(directory,action='quit')
            self.assertTrue(result['ok']);request=json.loads((Path(directory)/'control-targets.json').read_text())
            self.assertEqual(request['action'],'quit');self.assertNotIn('targets',request)
            self.assertEqual(request['expected_stop_intent_revision'],3)
            with patch.object(cli,'read_status',return_value=dict(status,supported_actions=[])):
                with self.assertRaises(TargetCommandError):cli.submit(directory,action='quit')


if __name__=='__main__':unittest.main(verbosity=2)
