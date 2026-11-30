"""Real Adapter/risk IPC -> Runner/pool/ledger; no HTTP or real browser.

The child uses the production terminal producer directly. Crawler main/browser
exception and cancellation behavior is covered by the separate handoff tests.
"""
from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from tests.test_on_demand_accounts import pool_setup
from tests.test_collection_recovery_runner import setup, producer, SUCCESS
from tests.test_collection_local_wait_runner import local, local_freeze
from backend.audit_agent import crawler_route
from backend.audit_agent.config import settings
from backend.audit_agent.crawler_adapter import MediaCrawlerAdapter
from backend.audit_agent.crawler_read_operation import CrawlerReadError
from backend.audit_agent.collection_recovery_runner import CollectionRecoveryRunner


CHILD = r'''
import argparse,json,os,sys,time
from pathlib import Path
def deny_network(event,args):
    if event in {'socket.connect','socket.getaddrinfo'}:
        raise RuntimeError('OFFLINE_NETWORK_FORBIDDEN')
sys.addaudithook(deny_network)
from tools.bound_proxy import initialize_bound_route,obtain_route_ack,emit_account_risk
from tools.request_authority import AuthorityClient
from tools.read_result import initialize,publish,set_phase,ReadFailure,IDENTITY_ENV
p=argparse.ArgumentParser()
p.add_argument('--save_data_path',required=True)
p.add_argument('--fixture-sequence',type=int,required=True)
a,_=p.parse_known_args()
initialize();set_phase('search')
route=initialize_bound_route();route.require_managed_ack(obtain_route_ack(route))
AuthorityClient(route).call('initialize')
identity=json.loads(os.environ[IDENTITY_ENV])
root=Path(a.save_data_path)/'douyin'
(root/'jsonl').mkdir(parents=True)
(root/'collection_status').mkdir()
rows=[{'aweme_id':name,'collection_route_provenance':{'account_id':identity['account_id']}}
      for name in ['first','second','third'][:a.fixture_sequence]]
(root/'jsonl/search_contents_fixture.jsonl').write_text('\n'.join(json.dumps(row) for row in rows))
for row in rows:
    (root/'collection_status'/('search-'+row['aweme_id']+'.json')).write_text(json.dumps(
        dict(stage='search',status='complete',content_id=row['aweme_id'],read_identity=identity)))
if a.fixture_sequence<3:
    emit_account_risk(route)
    # Give the real parent risk receiver/poll a deterministic unfinished interval.
    time.sleep(1.3)
    publish(ReadFailure('ACCOUNT_VERIFY','verification','account'),cleanup_complete=True)
else:
    publish(None,cleanup_complete=True)
'''


def test_real_risk_handoff_rotates_a_b_c_and_reuses_committed_work(local,tmp_path,monkeypatch):
    s=local
    crawler=Path(os.environ.get('MEDIACRAWLER_DIR') or settings.media_crawler_dir)
    for name,value in dict(media_crawler_dir=crawler,crawler_safety_enabled=True,
            crawler_browser_maintenance=False,crawler_child_output_max_bytes=1024*1024,
            crawler_child_output_max_files=50).items():
        monkeypatch.setattr(settings,name,value)
    monkeypatch.setattr(crawler_route,'_run_maintenance_probe',lambda bundle,**kw:
        crawler_route.route_contract().ProbeReceipt(bundle.snapshot.proxy_id,
            bundle.snapshot.config_revision,'offline-runner-probe','203.0.113.9',time.time()))
    monkeypatch.setattr('backend.task_admission.execution.launch_crawler',subprocess.Popen)
    worker=tmp_path/'offline-risk-producer.py'
    worker.write_text(CHILD)
    bundles=[]
    @contextmanager
    def route(account_id):
        bundle=crawler_route.acquire_route_execution(account_id,'run',s.owners[0],account_store=s.accounts)
        bundles.append(bundle)
        try:
            yield bundle
        finally:
            assert bundle.close()
    adapter=MediaCrawlerAdapter(crawler,account_store=s.accounts)
    calls=[]
    risk_before_runner={}
    def collect(claimed,bundle,directory):
        calls.append(claimed.account['id'])
        try:
            return adapter._run_command(command=[sys.executable,str(worker),'--save_data_path',str(directory),
                '--fixture-sequence',str(len(calls))],save_root=directory,platform='dy',max_notes=10,
                progress_callback=None,content_callback=None,account_id=claimed.account['id'],route_context=bundle)
        except CrawlerReadError:
            account=s.accounts.get(claimed.account['id'])
            risk_before_runner[account['id']]={key:account[key]
                for key in ('risk_count','recovery_incident','last_risk_at')}
            raise

    completed=s.runner.read('already-completed','search',{},producer(s,[SUCCESS]))
    s.runner.route_factory=route
    before=s.recovery.snapshot()
    frozen_plan=before['plan']
    completed_id=next(iter(before['attempts']))
    completed_attempt=before['attempts'][completed_id]
    result=s.runner.read('current-keyword','search',{'keyword':'offline'},collect)
    assert calls[0]==s.ids[0] and len(calls)==3 and set(calls)==set(s.ids)
    assert [row['aweme_id'] for row in result.contents]==['first','second','third']
    assert [row['collection_route_provenance']['account_id'] for row in result.contents]==calls
    state=s.recovery.snapshot()
    assert state['plan']==frozen_plan
    assert state['launches']==4
    assert state['attempts'][completed_id]==completed_attempt
    assert all(attempt['status']=='settled' for attempt in state['attempts'].values())
    current=sorted((a for a in state['attempts'].values() if a['work_id']!=completed_attempt['work_id']),
                   key=lambda a:a['sequence'])
    assert [a['account_id'] for a in current]==calls
    assert [a['read_result']['receipt']['code'] for a in current]==['ACCOUNT_VERIFY','ACCOUNT_VERIFY','READ_COMPLETE']
    assert all(not s.accounts.pending_account_operations(account) for account in s.ids)
    assert all(s.accounts.get(account)['pause_reason']=='ACCOUNT_CHALLENGE' for account in calls[:2])
    assert len(bundles)==3 and all(bundle.child_active is False for bundle in bundles)
    assert all(bundle.account_risk_recorded is True for bundle in bundles[:2])
    for account_id in calls[:2]:
        original=risk_before_runner[account_id]
        assert original['risk_count']==1 and original['recovery_incident']
        account=s.accounts.get(account_id)
        assert account['risk_count']==1
        assert {key:account[key] for key in original}==original
    rebuilt=CollectionRecoveryRunner(s.pool,s.recovery,s.health,s.runner.root,
        route,s.health.checkpoint,wait_policy='claim_local_v1')
    assert rebuilt.local_wait is s.runner.local_wait
    assert rebuilt.read('current-keyword','search',{'keyword':'offline'},collect).contents==result.contents
    assert rebuilt.read('already-completed','search',{},producer(s,[SUCCESS])).contents==completed.contents
    assert len(calls)==3 and len(s.calls)==1
    assert s.recovery.snapshot()['launches']==4


@pytest.mark.parametrize('mismatch',['account','operation','notification','claim_token'])
def test_foreign_route_risk_cannot_skip_current_verification_notification(local,monkeypatch,mismatch):
    """A truthy risk flag is not proof that this attempt's notification ran."""
    from backend.audit_agent.account_rotation import AccountRotationManager
    s=local
    notifications=[]
    def notify(claimed):
        notifications.append(claimed.account['id'])
        AccountRotationManager(s.accounts,s.pool.cipher).cool_down_after_risk(
            claimed.account['id'],require_verification=True)
    s.runner.on_verification=notify
    stop=s.runner._verification_stop
    def foreign_route(attempt_id,account_id,claimed=None,**kwargs):
        attempt=s.recovery.snapshot()['attempts'][attempt_id]
        route=SimpleNamespace(account_risk_recorded=mismatch!='notification',
            snapshot=SimpleNamespace(managed=True, account_id='another-account' if mismatch=='account' else account_id,
                operation_id='another-operation' if mismatch=='operation' else attempt['route_id']))
        if mismatch=='claim_token' and claimed is not None:
            assert route.account_risk_recorded is True and route.snapshot.managed is True
            assert route.snapshot.account_id==account_id==attempt['account_id']
            assert route.snapshot.operation_id==attempt['route_id']
            assert attempt['read_result']['receipt']['kind']=='verification'
            assert claimed.operation.token==attempt['account_operation_token']
            # Substitute only the evidence passed to this method; retain the real
            # pool claim for all acquisition, settlement, and release operations.
            claimed=SimpleNamespace(account=claimed.account,
                operation=SimpleNamespace(token=claimed.operation.token+'-foreign'))
        return stop(attempt_id,account_id,claimed,route=route)
    monkeypatch.setattr(s.runner,'_verification_stop',foreign_route)
    failure=('verification','account','search','ACCOUNT_VERIFY')
    result=s.runner.read('current','search',{},producer(s,[failure,SUCCESS]))
    assert result.contents==[{'id':'one'}]
    assert notifications==[s.calls[0]]
    assert len(s.calls)==2 and s.calls[0]!=s.calls[1]
    assert s.accounts.get(s.calls[0])['risk_count']==1
    assert all(a['status']=='settled' for a in s.recovery.snapshot()['attempts'].values())
