"""Real child/risk/terminal handoff; HTTP and browser objects are offline doubles."""
import json
import os
from pathlib import Path
import signal
import subprocess
import time

import pytest

from tests.test_crawler_adapter_output_handoff import handoff
from backend.audit_agent.config import settings
from backend.audit_agent.crawler_adapter import MediaCrawlerAdapter
from backend.audit_agent.crawler_read_operation import bind_read_operation, CrawlerReadError


CHILD = r'''
import argparse, asyncio, json, os, signal, sys
from pathlib import Path
from types import SimpleNamespace
def offline(event,args):
    if event in {'socket.connect','socket.getaddrinfo'}:
        raise RuntimeError('OFFLINE_NETWORK_FORBIDDEN')
sys.addaudithook(offline)
p=argparse.ArgumentParser()
p.add_argument('--save_data_path');p.add_argument('--fixture-mode');p.add_argument('--fixture-control')
a,_=p.parse_known_args();mode=a.fixture_mode;control=Path(a.fixture_control)
def event(name,**fields):
    with (control/'events.jsonl').open('a') as f:
        f.write(json.dumps(dict(event=name,**fields))+'\n')
import httpx, main
from tools.app_runner import run
from tools import read_result
from tools.bound_proxy import initialize_bound_route,obtain_route_ack,emit_account_risk
from tools.request_authority import AuthorityClient
from media_platform.douyin.core import DouYinCrawler
from media_platform.douyin.client import DouYinClient
calls=0
async def browser_close():
    global calls
    calls+=1;event('close_enter',call=calls)
    (control/'close-entered').touch()
    if mode=='close_failure':raise RuntimeError('offline close failure')
    await asyncio.sleep(60 if mode in {'hung_close','cancel'} and calls==1 else 2)
    event('close_complete',call=calls)
c=object.__new__(DouYinCrawler);c.cdp_manager=None
c.browser_context=SimpleNamespace(close=browser_close)
main.crawler=c;main.config.SAVE_DATA_OPTION='jsonl'
async def body():
    route=initialize_bound_route();route.require_managed_ack(obtain_route_ack(route))
    AuthorityClient(route).call('initialize');read_result.set_phase('search')
    root=Path(a.save_data_path)/'douyin';(root/'jsonl').mkdir(parents=True)
    (root/'collection_status').mkdir()
    (root/'jsonl/search_contents_fixture.jsonl').write_text(json.dumps({'aweme_id':'confirmed'}))
    identity=json.loads(os.environ[read_result.IDENTITY_ENV])
    (root/'collection_status/search-proof.json').write_text(json.dumps(dict(
        stage='search',status='complete',content_id='confirmed',read_identity=identity)))
    client=object.__new__(DouYinClient);client._bound_proxy_session=SimpleNamespace(snapshot=route)
    async def response(*args,**kwargs):
        if mode=='unknown':
            emit_account_risk(route)
            raise RuntimeError('unclassified read error')
        return httpx.Response(200,json={'need_verify':True},request=httpx.Request('GET','https://offline.invalid/search'))
    client._send=response
    async with c._browser_lifetime():
        if mode.startswith('success_'):return
        await client.request('GET','https://offline.invalid/search')
main._main=body
original_cleanup=main.async_cleanup
async def cleanup():
    await original_cleanup()
    if mode=='foreign_receipt':
        fd=int(os.environ[read_result.FD_ENV]);data=json.loads(os.pread(fd,8192,0))
        data['identity']['attempt_id']='foreign'
        os.ftruncate(fd,0);os.pwrite(fd,json.dumps(data).encode(),0)
    if mode=='stubborn_leader':signal.signal(signal.SIGTERM,signal.SIG_IGN)
    (control/'receipt-ready').touch()
    if mode in {'published_then_lingers','cancel_during_drain','fenced_during_drain',
                'stop_permission_denied','stop_observation_failed','stubborn_leader'}:await asyncio.sleep(60)
try:run(main.main,cleanup,cleanup_timeout_seconds=15)
finally:event('finished',error=type(main._read_error).__name__,close_calls=calls,
    reference_cleared=c.browser_context is None)
'''


@pytest.mark.parametrize('mode', ['graceful', 'published_then_lingers', 'close_failure',
                                 'hung_close', 'cancel', 'unknown', 'foreign_receipt',
                                 'cancel_during_drain', 'fenced_during_drain',
                                 'cancel_during_finalizer', 'fenced_during_finalizer',
                                 'success_risk_finalizer', 'success_cancel_finalizer',
                                 'stop_permission_denied', 'stop_observation_failed', 'stubborn_leader'])
def test_risk_notification_handoff(handoff,monkeypatch,mode):
    item=handoff
    executable=Path(settings.crawler_login_python)
    if not executable.is_file():
        pytest.skip('requires CRAWLER_LOGIN_PYTHON with Crawler dependencies')
    (item.tmp_path/'worker.py').write_text(CHILD)
    children=[]
    def launch(*args,**kwargs):
        child=subprocess.Popen(*args,**kwargs);children.append(child);return child
    monkeypatch.setattr('backend.task_admission.execution.launch_crawler',launch)
    from backend.audit_agent import crawler_adapter as module
    monkeypatch.setattr(module,'_VERIFICATION_DRAIN_GRACE_SECONDS',.2 if mode in {
        'published_then_lingers','hung_close','cancel_during_drain','fenced_during_drain',
        'stop_permission_denied','stop_observation_failed','stubborn_leader'} else 15,raising=False)
    late_cancel=[]
    from backend.audit_agent.crawler_route import RouteReceiptPipe
    close_receipt=RouteReceiptPipe.close
    def finish_receipt(pipe):
        result=close_receipt(pipe)
        if mode in {'cancel_during_finalizer','success_cancel_finalizer'}:late_cancel.append(True)
        if mode=='fenced_during_finalizer':item.bundle.route_error='PROXY_EXIT_CHANGED'
        if mode=='success_risk_finalizer':item.bundle.account_risk_recorded=True
        return result
    monkeypatch.setattr(RouteReceiptPipe,'close',finish_receipt)
    signals=[];signal_times=[];stop_failures=[];killpg=os.killpg
    def observe(pgid,sig):
        if sig==signal.SIGTERM and mode=='stop_permission_denied' and not stop_failures:
            assert children[0].poll() is None and pgid==children[0].pid
            stop_failures.append('permission')
            raise PermissionError(1,'isolated live-group denial')
        result=killpg(pgid,sig)
        if sig:
            signals.append(sig)
            signal_times.append(time.monotonic())
        if sig==signal.SIGTERM and mode=='cancel_during_drain':late_cancel.append(True)
        if sig==signal.SIGTERM and mode=='fenced_during_drain':item.bundle.route_error='EXECUTION_FENCED'
        return result
    monkeypatch.setattr(os,'killpg',observe)
    if mode=='stop_observation_failed':
        from backend.audit_agent import crawler_route
        original_probe=crawler_route._probe_process_group_stopped
        def failed_observation(process):
            if process is children[0] and not stop_failures and process.poll() is None:
                stop_failures.append('observation')
                raise subprocess.TimeoutExpired(['ps'],2)
            return original_probe(process)
        monkeypatch.setattr(crawler_route,'_probe_process_group_stopped',failed_observation)
    def started():
        marker='receipt-ready' if mode in {'published_then_lingers','cancel_during_drain','fenced_during_drain',
            'stop_permission_denied','stop_observation_failed','stubborn_leader'} else 'close-entered'
        deadline=time.monotonic()+25
        while not ((item.control/marker).exists() and getattr(item.bundle,'account_risk_recorded',False)):
            if children[0].poll() is not None:
                # Fast completed failures still exercise the real terminal parser.
                break
            assert time.monotonic()<deadline,'child never reached offline barrier'
            time.sleep(.01)
    adapter=MediaCrawlerAdapter(account_store=item.bundle.account_store)
    def invoke(**kw):
        return adapter._run_command_locked(
            [str(executable),str(item.tmp_path/'worker.py'),'--save_data_path',str(kw['save_root']),
             '--fixture-mode',mode,'--fixture-control',str(item.control)],
            kw['save_root'],'dy',100,None,None,
            stop_checker=lambda:bool(late_cancel) or (mode=='cancel' and (item.control/'close-entered').exists()),
            account_id=item.bundle.snapshot.account_id,route_context=item.bundle,started_callback=started)
    monkeypatch.setattr(adapter,'_run_command_impl',invoke)
    terminal=item.tmp_path/'terminal.json'
    with bind_read_operation(operation_token='intent',attempt_id='attempt',payload_hash='hash',
            account_id=item.bundle.snapshot.account_id,phase='search',receipt_path=terminal) as op:
        with pytest.raises(Exception) as caught:
            adapter._run_command(save_root=item.tmp_path/'published',platform='dy')
        assert item.bundle.close()
        if mode in {'fenced_during_drain','fenced_during_finalizer','stop_permission_denied','stop_observation_failed'}:
            with pytest.raises(RuntimeError,match='READ_SAFE_END_UNCONFIRMED'):op.confirm_safe_end()
        else:
            op.confirm_safe_end()
        if mode in {'graceful','published_then_lingers','stubborn_leader'}:
            assert isinstance(caught.value,CrawlerReadError)
            assert op.receipt['code']=='ACCOUNT_VERIFY'
            assert op.receipt['effect']=='read'
            assert [row['aweme_id'] for row in caught.value.partial_output.contents]==['confirmed']
            assert item.events.index('final')<item.events.index('cleanup')
            if mode=='graceful':assert signal.SIGTERM not in signals
        elif mode=='unknown':
            assert op.receipt['code']=='READ_RESULT_UNKNOWN'
            assert op.failure_evidence.outcome.value=='unknown'
        else:
            assert op.receipt is None
        if mode=='hung_close':
            raw=json.loads(terminal.read_text())
            assert raw['cleanup_complete'] is False
            assert raw['code']=='ACCOUNT_VERIFY'
        if mode in {'cancel_during_drain','fenced_during_drain',
                    'cancel_during_finalizer','fenced_during_finalizer'}:
            raw=json.loads(terminal.read_text())
            assert raw['code']=='ACCOUNT_VERIFY' and raw['cleanup_complete'] is True
            if mode.endswith('drain'):assert signal.SIGTERM in signals
        if mode.startswith('success_'):
            assert json.loads(terminal.read_text())['code']=='READ_COMPLETE'
            assert isinstance(caught.value,CrawlerReadError)
        if mode in {'stop_permission_denied','stop_observation_failed'}:
            assert len(stop_failures)==1
            assert 'final' in item.events  # Later stop success cannot erase the original failure.
            assert op.receipt is None and not op._drained
        if mode=='stubborn_leader':
            assert signals==[signal.SIGTERM,signal.SIGKILL]
            # dy now uses the existing shared 2-second TERM grace, then bounded
            # wait/drain, rather than the adapter's separate 10+5 second path.
            assert 1.5 <= signal_times[1]-signal_times[0] < 8
        with pytest.raises(ProcessLookupError):os.killpg(children[0].pid,0)


def test_completed_verification_never_sends_redundant_kill(handoff, monkeypatch):
    original=os.killpg
    rejected=[]
    def exited_group(pgid,sig):
        assert handoff.spools and pgid==handoff.spools[0]._process.pid
        if sig==signal.SIGKILL:
            try:original(pgid,0)
            except ProcessLookupError:
                rejected.append(sig)
                raise PermissionError(1,'isolated exited-group denial')
        return original(pgid,sig)
    monkeypatch.setattr(os,'killpg',exited_group)
    test_risk_notification_handoff(handoff,monkeypatch,'published_then_lingers')
    assert rejected==[]
