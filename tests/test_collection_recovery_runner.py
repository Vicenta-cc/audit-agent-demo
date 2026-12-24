"""Offline controller acceptance: actual pool/locks/ledger, typed fake producer."""
from contextlib import contextmanager
from dataclasses import asdict
import json
import os
from pathlib import Path
import time
from types import SimpleNamespace

import pytest

from tests.test_on_demand_accounts import pool_setup
from backend.audit_agent.collection_recovery_runner import CollectionRecoveryRunner, RecoveryDeferred
from backend.audit_agent.crawler_adapter import CrawlOutput, CrawlerVerificationError
from backend.audit_agent.crawler_read_operation import current_read_operation, CrawlerReadError


@pytest.fixture
def setup(pool_setup, tmp_path, monkeypatch):
    s = pool_setup
    s.health.deadline = time.monotonic() + 300
    s.calls, s.closed = [], []
    s.issued = []
    def issue(route):
        operation = current_read_operation()
        attempt = s.recovery.snapshot()['attempts'][operation.identity.attempt_id]
        assert attempt['route_id'] == route.snapshot.operation_id
        assert attempt['status'] == 'pending'
        s.issued.append(route.snapshot.operation_id)
    monkeypatch.setattr('backend.audit_agent.crawler_route.issue_route_execution', issue)
    @contextmanager
    def route(account_id):
        yield SimpleNamespace(snapshot=SimpleNamespace(operation_id='route-'+account_id,
                              observed_exit_ip='192.0.2.1',exit_generation=1))
        s.closed.append(account_id)
    s.route = route
    s.runner = CollectionRecoveryRunner(s.pool, s.recovery, s.health, tmp_path/'outputs',
        route, s.health.checkpoint, clock_ms=lambda:s.clock[0], sleep=s.pool.sleep)
    return s


def producer(s, kinds):
    def read(claimed, route, directory):
        account = claimed.account['id']
        s.calls.append(account)
        operation = current_read_operation()
        operation.environment(account)
        kind, scope, phase, code = kinds[min(len(s.calls)-1, len(kinds)-1)]
        record = dict(version=1, identity=asdict(operation.identity), status='success' if kind=='empty' else 'failed',
            kind=kind, scope=scope, code=code, cleanup_complete=True, producer_phase=phase,
            internal_startup_retries=0, effect='read')
        os.write(operation.pass_fds[0], json.dumps(record).encode())
        operation.capture_after_drain()
        operation._adapter_returned = True
        if kind != 'empty':
            raise CrawlerReadError(operation)
        return CrawlOutput('dy', [{'id':'one'}], [], directory)
    return read


SUCCESS = ('empty','unknown','search','READ_COMPLETE')
AUTH = ('auth_invalid','account','search','ACCOUNT_AUTH_INVALID')


def test_auth_a_b_then_c_and_durable_success_reuse(setup):
    s = setup
    read = producer(s, [AUTH, AUTH, SUCCESS])
    result = s.runner.read('keyword','search',{'keyword':'sample'},read)
    assert result.contents == [{'id':'one'}]
    assert len(set(s.calls)) == 3
    state = s.recovery.snapshot()
    assert state['auth_failures'] == 2 and state['launches'] == 3
    assert all(a['status']=='settled' for a in state['attempts'].values())
    assert len(s.closed) == 3
    assert s.runner.read('keyword','search',{'keyword':'sample'},read).contents == result.contents
    assert len(s.calls) == 3


def test_success_hook_failure_is_not_replayed(setup):
    s = setup
    hooks=[]
    def hook(*args):
        hooks.append(True)
        raise RuntimeError('delivery failed')
    read=producer(s,[SUCCESS])
    for _ in range(2):
        with pytest.raises(RecoveryDeferred, match='SUPPLEMENT_DEFERRED') as error:
            s.runner.read('w','search',{},read,hook)
        assert error.value.reason in {'delivery_pending_original_account','reconcile_original_attempt'}
    assert len(s.calls)==len(hooks)==1
    assert list(s.recovery.snapshot()['attempts'].values())[0]['status']=='pending'


def test_parent_media_evidence_survives_until_hook_but_is_not_serialized(setup):
    from backend.audit_agent.ordinary_comment_media import OrdinaryMediaItem
    s = setup
    read = producer(s, [SUCCESS])
    evidence = {'run_id': 'current-child', 'hashes': {'media': 'verified'}, 'final': True}
    hooks = []
    def wrapped_read(*args):
        output = read(*args)
        output.contents = [OrdinaryMediaItem(output.contents[0], evidence)]
        return output
    def prepare(output, route, directory):
        assert output.contents[0].media_handoff is evidence
        provisional = json.loads((directory / 'provisional.json').read_text())
        assert provisional['output']['contents'] == [{'id': 'one'}]
        assert 'media_handoff' not in json.dumps(provisional)
        hooks.append(True)
    result = s.runner.read('detail-media', 'detail', {'id': 'one'}, wrapped_read, prepare)
    assert result.contents == [{'id': 'one'}]
    assert hooks == [True] and len(s.calls) == 1
    assert all(a['status'] == 'settled' for a in s.recovery.snapshot()['attempts'].values())
    replay = s.runner.read('detail-media', 'detail', {'id': 'one'}, wrapped_read, prepare)
    assert replay.contents == result.contents
    assert hooks == [True] and len(s.calls) == 1


def test_unknown_receipt_preserves_pending_and_never_replays(setup):
    s=setup
    def read(claimed,route,directory):
        s.calls.append(claimed.account['id'])
        operation=current_read_operation()
        operation.environment(claimed.account['id'])
        operation.capture_after_drain()
        operation._adapter_returned=True
        raise RuntimeError('untyped')
    for _ in range(2):
        with pytest.raises(RecoveryDeferred):
            s.runner.read('w','search',{},read)
    assert len(s.calls)==1
    assert list(s.recovery.snapshot()['attempts'].values())[0]['status']=='pending'


@pytest.mark.parametrize('zero_probe', ['eperm', 'exists'])
@pytest.mark.parametrize('publish_receipt', [True, False])
def test_zombie_group_spool_receipt_and_ledger_share_the_stop_contract(
    setup, tmp_path, monkeypatch, zero_probe, publish_receipt,
):
    """Real child/output/receipt/account ledger; only the post-exit OS view is synthetic.

    The Route factory remains this module's offline fixture. Actual adapter and
    Route closure are covered by test_crawler_read_operation's handoff fixture.
    """
    import subprocess
    import sys
    from backend.audit_agent import crawler_route
    from backend.audit_agent.crawler_child_outputs import ChildOutputSpool

    s = setup
    events = []

    def read(claimed, route, directory):
        account = claimed.account['id']
        s.calls.append(account)
        operation = current_read_operation()
        destination = directory / 'published'
        destination.mkdir()
        state = tmp_path / 'private-child-state'
        state.mkdir(mode=0o700)
        spool = ChildOutputSpool.create(state, os.geteuid(), os.getegid(), destination, 10000, 10)
        script = """import sys
from pathlib import Path
from tools.read_result import publish
sys.stdin.read()
root = Path(sys.argv[1]) / 'douyin/videos'
root.mkdir(parents=True)
(root / 'final.mp4').write_bytes(b'final')
if sys.argv[2] == 'yes': publish(None, cleanup_complete=True)
"""
        process = subprocess.Popen([sys.executable, '-c', script, str(spool.child_root),
            'yes' if publish_receipt else 'no'], stdin=subprocess.PIPE, start_new_session=True,
            pass_fds=operation.pass_fds, env=dict(os.environ, **operation.environment(account)))
        try:
            spool.bind_process_group(process)
        finally:
            process.communicate(timeout=5)
        assert process.returncode == 0
        with monkeypatch.context() as observations:
            observations.setattr(subprocess, 'run', lambda *a, **k:
                SimpleNamespace(stdout=f'{process.pid} Z\n'))
            def probe(pgid, sig):
                assert pgid == process.pid and sig == 0, 'a stopped group must not be signaled'
                if zero_probe == 'eperm':
                    raise PermissionError(1, 'zombie-only group')
            observations.setattr(os, 'killpg', probe)
            crawler_route._stop_probe_process_group(process)
            crawler_route.assert_profile_browser_stopped(account)
            spool.sync_final()
            operation.capture_after_drain()
            spool.cleanup()
        events.append('handoff')
        operation._adapter_returned = True
        assert (destination / 'douyin/videos/final.mp4').read_bytes() == b'final'
        return CrawlOutput('dy', [{'id': 'one'}], [], destination)

    if publish_receipt:
        result = s.runner.read('zombie', 'search', {}, read)
        assert result.contents == [{'id': 'one'}]
        assert s.runner.read('zombie', 'search', {}, read).contents == result.contents
    else:
        for _ in range(2):
            with pytest.raises(RecoveryDeferred):
                s.runner.read('zombie', 'search', {}, read)
    assert events == ['handoff'] and len(s.calls) == 1
    attempts = list(s.recovery.snapshot()['attempts'].values())
    assert len(attempts) == 1
    assert attempts[0]['status'] == ('settled' if publish_receipt else 'pending')


def test_unknown_homepage_bounded_diagnosis_does_not_reach_c(setup):
    s=setup
    read=producer(s,[('search_timeout','unknown','homepage','PAGE_INITIALIZATION_TIMEOUT')])
    with pytest.raises(RecoveryDeferred) as error:
        s.runner.read('w','search',{},read)
    assert error.value.reason=='shared_resource_cooldown'
    assert len(s.calls)==3 and len(set(s.calls))==2  # fixture frozen R=1
    state=s.recovery.snapshot()
    assert state['local_retries']==1 and state['shared_cooldowns']
    with pytest.raises(RecoveryDeferred):
        s.runner.read('w','search',{},read)
    assert len(s.calls)==3


@pytest.mark.parametrize('failure',[
    ('rate_limit','shared','search','HTTP_429'),
    ('verification','account','search','PLATFORM_VERIFICATION_REQUIRED'),
])
def test_no_rotation_without_verification_isolation_or_during_rate_limit(setup,failure):
    s=setup
    seen=[]
    s.runner.on_verification=lambda claimed:seen.append(claimed.account['id'])
    with pytest.raises((RecoveryDeferred,CrawlerVerificationError)):
        s.runner.read('w','search',{},producer(s,[failure]))
    assert len(s.calls)==1
    assert bool(seen)==(failure[0]=='verification')


def test_payload_change_cannot_reuse_success(setup):
    s=setup
    read=producer(s,[SUCCESS])
    s.runner.read('w','search',{'keyword':'a'},read)
    with pytest.raises(ValueError):
        s.runner.read('w','search',{'keyword':'b'},read)
    assert len(s.calls)==1


def test_output_hash_mismatch_is_not_a_read_retry(setup):
    s=setup
    read=producer(s,[SUCCESS])
    s.runner.read('w','search',{},read)
    attempt=next(iter(s.recovery.snapshot()['attempts'].values()))
    Path(attempt['read_result']['output_ref']).write_text('{}')
    with pytest.raises(RecoveryDeferred) as error:
        s.runner.read('w','search',{},read)
    assert error.value.reason=='output_reconciliation_required' and len(s.calls)==1


def test_plain_verification_hard_stops_actual_account_and_keeps_pending(setup):
    from backend.audit_agent.crawler_adapter import CrawlerVerificationError
    s=setup
    seen=[]
    s.runner.on_verification=lambda claimed:seen.append(claimed.account['id'])
    def read(claimed,route,directory):
        raise CrawlerVerificationError('verification')
    with pytest.raises(CrawlerVerificationError):
        s.runner.read('w','search',{},read)
    assert seen==[s.ids[0]]
    assert next(iter(s.recovery.snapshot()['attempts'].values()))['status']=='pending'


def test_route_close_unknown_preserves_original_pending(setup):
    s=setup
    @contextmanager
    def route(account_id):
        with s.route(account_id) as route:
            yield route
        raise RuntimeError('close unknown')
    s.runner.route_factory=route
    with pytest.raises(RecoveryDeferred):
        s.runner.read('w','search',{},producer(s,[SUCCESS]))
    assert next(iter(s.recovery.snapshot()['attempts'].values()))['status']=='pending'
    assert len(s.calls)==1


def test_cancel_before_read_never_launches(setup):
    from backend.investigation_creation.errors import LeaseLostError
    s=setup
    def cancelled():raise LeaseLostError('cancelled')
    s.runner.check=cancelled
    with pytest.raises(LeaseLostError):
        s.runner.read('w','search',{},producer(s,[SUCCESS]))
    assert not s.calls and s.recovery.snapshot()['launches']==0


def test_capacity_busy_waits_without_spending_launch(setup):
    from backend.audit_agent.crawler_route import RouteCapacityBusy
    s=setup
    entries=[]
    @contextmanager
    def route(account_id):
        entries.append(account_id)
        if len(entries)==1:raise RouteCapacityBusy('exit_capacity')
        with s.route(account_id) as route:yield route
    s.runner.route_factory=route
    assert s.runner.read('w','search',{},producer(s,[SUCCESS])).contents
    assert s.recovery.snapshot()['launches']==1
    assert s.recovery.snapshot()['wait_used_ms']==1000


@pytest.mark.parametrize('scope', ['account', 'unknown'])
def test_verification_rotates_three_accounts_and_survives_restart(setup, monkeypatch, scope):
    s = setup
    read = producer(s, [('verification',scope,'search','HTTP_403'),
                        ('verification',scope,'search','PLATFORM_VERIFICATION_REQUIRED'), SUCCESS])
    original = s.recovery.record_disposition
    monkeypatch.setattr(s.recovery, 'record_disposition', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('crash')))
    with pytest.raises(RuntimeError, match='crash'):
        s.runner.read('w','search',{},read)
    assert s.recovery.snapshot()['launches'] == 1
    monkeypatch.setattr(s.recovery, 'record_disposition', original)
    s.runner = CollectionRecoveryRunner(s.pool, s.recovery, s.health, s.runner.root, s.route,
                                       s.health.checkpoint, clock_ms=lambda:s.clock[0], sleep=s.pool.sleep)
    result = s.runner.read('w','search',{},read)
    assert result.contents and len(set(s.calls)) == 3 and len(s.closed) == 3
    state = s.recovery.snapshot()
    assert state['launches'] == 3 and state['local_retries'] == 0
    failed = [a for a in state['attempts'].values() if a['read_result']['receipt']['kind']=='verification']
    assert all(a['read_result']['receipt']['scope']==scope for a in failed)
    assert all(s.accounts.get(a['account_id'])['pause_reason']=='ACCOUNT_CHALLENGE' for a in failed)
    # A later authorized account-clear must not reactivate a historical task stop.
    with s.accounts._connect() as db:
        db.executemany("UPDATE crawler_accounts SET pause_reason='',route_state='normal' WHERE id=?",
                       [(a['account_id'],) for a in failed])
    assert s.runner.read('w','search',{},read).contents == result.contents
    assert len(s.calls) == 3


def test_restart_after_settlement_preserves_local_retry_budget(setup,monkeypatch):
    s=setup
    original=s.recovery.record_disposition
    def crash(*args,**kwargs):raise RuntimeError('crash before retry accounting')
    monkeypatch.setattr(s.recovery,'record_disposition',crash)
    read=producer(s,[('browser_start','browser','browser_start','BROWSER_START_FAILED'),SUCCESS])
    with pytest.raises(RuntimeError,match='crash'):
        s.runner.read('w','search',{},read)
    monkeypatch.setattr(s.recovery,'record_disposition',original)
    assert s.runner.read('w','search',{},read).contents
    assert s.calls==[s.ids[0],s.ids[0]]
    assert s.recovery.snapshot()['local_retries']==1


def test_sql_busy_before_prepare_does_not_launch(setup,monkeypatch):
    import sqlite3
    s=setup
    def busy(*args,**kwargs):
        error=sqlite3.OperationalError('busy')
        error.sqlite_errorcode=sqlite3.SQLITE_BUSY
        raise error
    monkeypatch.setattr(s.recovery,'prepare',busy)
    with pytest.raises(RecoveryDeferred):
        s.runner.read('w','search',{},producer(s,[SUCCESS]))
    assert not s.calls and s.recovery.snapshot()['launches']==0


def test_unknown_prepare_commit_does_not_authorize_launch(setup,monkeypatch):
    from backend.audit_agent.collection_recovery_store import RecoveryCommitUnknown
    s=setup
    original=s.recovery._commit
    def uncertain(db):
        original(db)
        raise RuntimeError('lost response')
    monkeypatch.setattr(s.recovery,'_commit',uncertain)
    with pytest.raises(RecoveryDeferred):
        s.runner.read('w','search',{},producer(s,[SUCCESS]))
    assert not s.calls


def test_missing_exit_is_not_stringified_as_valid_identity(setup):
    s=setup
    @contextmanager
    def route(account_id):
        yield SimpleNamespace(snapshot=SimpleNamespace(operation_id='route',
                              observed_exit_ip=None,exit_generation=1))
    s.runner.route_factory=route
    with pytest.raises(RecoveryDeferred):
        s.runner.read('w','search',{},producer(s,[SUCCESS]))
    assert not s.calls and s.recovery.snapshot()['launches']==0


def test_shared_fault_key_records_exit_generation(setup):
    s=setup
    with pytest.raises(RecoveryDeferred):
        s.runner.read('w','search',{},producer(s,[('rate_limit','shared','search','HTTP_429')]))
    key=next(iter(s.recovery.snapshot()['shared_cooldowns']))
    assert json.loads(json.loads(key)[0])==['192.0.2.1',1]


def test_completed_reads_returns_bound_input_without_read_or_callbacks(setup):
    s=setup
    s.runner.read('detail-one','detail',{'ids':['one']},producer(s,[SUCCESS]))
    s.runner.on_account=lambda _:pytest.fail('must not acquire')
    s.runner.route_factory=lambda _:pytest.fail('must not request Route')
    results=s.runner.completed_reads('detail')
    assert [(w,d,o.contents) for w,d,o in results]==[
        ('detail-one',{'ids':['one']},[{'id':'one'}])]
    assert s.runner.completed_reads('search')==[] and len(s.calls)==1


@pytest.mark.parametrize('blocker',['pending','wait','clock'])
def test_completed_reads_blocks_unreconciled_state(setup,blocker):
    s=setup
    s.runner.read('w','detail',{},producer(s,[SUCCESS]))
    if blocker=='pending':
        from backend.audit_agent.collection_recovery import Effect
        s.recovery.prepare('pending',account_id=s.ids[0],auth_generation='generation',
            route_id='route',incident_id='other',phase='search',effect=Effect.READ,now_ms=1000)
    else:
        s.recovery.wait('wait',event='begin',now_ms=1000,reason='reconcile')
        if blocker=='clock':
            s.recovery.wait('clock',event='end',now_ms=999,reason='reconcile')
    with pytest.raises(RecoveryDeferred):s.runner.completed_reads('detail')
    assert len(s.calls)==1


@pytest.mark.parametrize('target',['descriptor','receipt','route'])
def test_completed_reads_rejects_changed_binding(setup,monkeypatch,target):
    import hashlib
    s=setup
    s.runner.read('w','detail',{'ids':['one']},producer(s,[SUCCESS]))
    state=s.recovery.snapshot()
    attempt=next(iter(state['attempts'].values()))
    if target=='descriptor':
        state['works']['w']['descriptor']['input']={'ids':['other']}
    elif target=='receipt':
        attempt['read_result']['receipt']['identity']['account_id']='other'
    else:
        path=Path(attempt['read_result']['output_ref'])
        record=json.loads(path.read_text());record['route_id']='other'
        path.write_text(json.dumps(record))
        attempt['read_result']['output_sha256']=hashlib.sha256(path.read_bytes()).hexdigest()
    monkeypatch.setattr(s.recovery,'snapshot',lambda:state)
    with pytest.raises(RecoveryDeferred):s.runner.completed_reads('detail')
    assert len(s.calls)==1


def test_completed_reads_keeps_delivery_pending_blocked(setup):
    s=setup
    def hook(*args):raise RuntimeError('delivery interrupted')
    with pytest.raises(RecoveryDeferred):
        s.runner.read('w','detail',{},producer(s,[SUCCESS]),hook)
    with pytest.raises(RecoveryDeferred) as error:s.runner.completed_reads('detail')
    assert error.value.reason=='reconcile_original_attempt'


def test_read_reuse_also_blocks_active_wait(setup):
    s=setup
    read=producer(s,[SUCCESS])
    s.runner.read('w','detail',{},read)
    s.recovery.wait('wait',event='begin',now_ms=1000,reason='reconcile')
    with pytest.raises(RecoveryDeferred) as error:s.runner.read('w','detail',{},read)
    assert error.value.reason=='reconcile_active_wait' and len(s.calls)==1


def test_success_hook_changes_are_in_final_output_and_replay(setup):
    s=setup
    def hook(output,route,directory):
        output.contents[0]['media_ready']=True
        output.contents[0]['localpath']=str(directory/'verified.jpg')
    result=s.runner.read('w','detail',{},producer(s,[SUCCESS]),hook)
    assert result.contents[0]['media_ready'] is True
    assert result.contents[0]['localpath'].endswith('verified.jpg')
    assert s.runner.completed_reads('detail')[0][2].contents==result.contents
    assert s.runner.read('w','detail',{},lambda *a:pytest.fail('replayed')).contents==result.contents
    provisional=next(s.runner.root.glob('*/provisional.json'))
    assert 'media_ready' not in json.loads(provisional.read_text())['output']['contents'][0]


def test_notification_without_isolation_remains_deferred_without_replay(setup):
    s=setup
    notifications=[]
    s.runner.on_verification=lambda claimed:notifications.append(claimed.account['id'])
    read=producer(s,[AUTH,('verification','account','search','PLATFORM_VERIFICATION_REQUIRED')])
    for _ in range(2):
        with pytest.raises(CrawlerVerificationError) as stopped:
            s.runner.read('w','search',{},read)
        assert stopped.value.account_id==s.calls[-1]
        assert stopped.value.actual_account_id==s.calls[-1]
        assert stopped.value.reason=='platform_verification_required'
        assert stopped.value.account_risk_recorded is True
        assert stopped.value.verification_delivery_pending is False
    assert len(s.calls)==2 and notifications==[s.calls[-1]] and s.calls[-1]!=s.ids[0]


def test_verification_callback_unknown_stays_hard_stop_without_replay(setup):
    s=setup
    notifications=[]
    def callback(claimed):
        notifications.append(claimed.account['id'])
        raise RuntimeError('unknown risk submission')
    s.runner.on_verification=callback
    read=producer(s,[('verification','account','search','PLATFORM_VERIFICATION_REQUIRED')])
    for _ in range(2):
        with pytest.raises(CrawlerVerificationError) as stopped:
            s.runner.read('w','search',{},read)
        assert stopped.value.account_id==s.ids[0]
        assert stopped.value.account_risk_recorded is False
        assert stopped.value.verification_delivery_pending is True
        assert stopped.value.reason=='verification_delivery_pending'
        assert stopped.value.actual_account_id==s.ids[0]
    assert len(notifications)==len(s.calls)==1


def test_plain_verification_restart_preserves_callback_completion(setup):
    s=setup
    notifications=[]
    s.runner.on_verification=lambda claimed:notifications.append(claimed.account['id'])
    def read(*args):raise CrawlerVerificationError('plain verification')
    for _ in range(2):
        with pytest.raises(CrawlerVerificationError) as stopped:
            s.runner.read('w','search',{},read)
        assert stopped.value.account_risk_recorded is True
        assert stopped.value.account_id==s.ids[0]
    assert notifications==[s.ids[0]]
    assert next(iter(s.recovery.snapshot()['attempts'].values()))['status']=='pending'


@pytest.mark.parametrize('restart',[False,True])
def test_auth_wait_accepts_new_generation_without_refunding_budget(setup,restart):
    s=setup
    s.recovery.record_local_retry('prior-retry',incident_id='w',account_id=s.ids[0])
    read=producer(s,[AUTH,AUTH,AUTH,SUCCESS])
    old_generation={}
    waits=[]
    def wait(seconds):
        s.clock[0]+=int(seconds*1000)
        state=s.recovery.snapshot()
        assert state['auth_failures']==3 and state['launches']==3
        assert len(s.calls)==3  # failed generations are never read again
        waits.append(True)
        if len(waits)==1:
            attempt=next(a for a in state['attempts'].values() if a['account_id']==s.ids[0])
            revision,generation=json.loads(attempt['auth_generation'])
            old_generation['value']=attempt['auth_generation']
            # A stale active flag alone cannot undo ledger generation isolation.
            with s.accounts._connect() as db:
                db.execute("UPDATE crawler_accounts SET status='active',auth_state_revision=? WHERE id=?",
                           (revision,s.ids[0]))
            if restart:raise RuntimeError('offline process boundary')
        else:
            # Offline stand-in for a completed verified credential refresh.
            s.accounts.save_douyin_auth_state(s.ids[0],s.pool.cipher.encrypt({'cookies':[{'name':'fresh'}]}))
    s.pool.sleep=wait
    if restart:
        with pytest.raises(RuntimeError,match='offline process boundary'):
            s.runner.read('w','search',{},read)
        s.runner=CollectionRecoveryRunner(s.pool,s.recovery,s.health,s.runner.root,s.route,
            s.health.checkpoint,clock_ms=lambda:s.clock[0],sleep=wait)
    result=s.runner.read('w','search',{},read)
    assert result.contents==[{'id':'one'}] and len(waits)==2
    state=s.recovery.snapshot()
    assert state['auth_failures']==3 and state['launches']==4 and state['local_retries']==1
    assert state['wait_used_ms']==2000
    assert len(state['auth_invalid'])==3 and s.calls[-1]==s.ids[0]
    success=next(a for a in state['attempts'].values() if a['read_result']['receipt']['status']=='success')
    assert success['auth_generation']!=old_generation['value']
    assert state['launch_limit']==18


def test_unknown_hook_preserves_real_account_fd_and_blocks_other_work_and_claim(setup):
    import subprocess
    import sys
    from backend.task_admission import resources
    from backend.audit_agent.collection_recovery_store import CollectionRecoveryStore
    s=setup
    def hook(*args):raise RuntimeError('unknown parent mutation')
    with pytest.raises(RecoveryDeferred):
        s.runner.read('w','detail',{},producer(s,[SUCCESS]),hook)
    attempt=next(iter(s.recovery.snapshot()['attempts'].values()))
    assert attempt['status']=='pending' and attempt['read_result']['receipt']['status']=='success'
    assert s.accounts.get_account_operation(attempt['account_operation_token'])['state']=='pending'
    script="""import fcntl,sys
with open(sys.argv[1],'a+b') as fd:
 try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
 except BlockingIOError:print('blocked')
 else:raise SystemExit('unsafe account reuse')
"""
    child=subprocess.run([sys.executable,'-c',script,str(resources.account_lock_path('dy',s.ids[0]))],
                         capture_output=True,text=True,timeout=5)
    assert child.returncode==0 and child.stdout.strip()=='blocked'
    for work in ['w','other']:
        with pytest.raises(RecoveryDeferred):
            s.runner.read(work,'detail',{},lambda *a:pytest.fail('must not read'))
    with s.admission.connect() as db:
        db.execute("UPDATE investigation_runs SET claim_token='new-claim' WHERE id='run'")
    s.runner.recovery=CollectionRecoveryStore(s.recovery.db_path,'run','new-claim',local_health_check=lambda:None)
    s.runner.check=lambda:None
    with pytest.raises(RecoveryDeferred):
        s.runner.read('third','detail',{},lambda *a:pytest.fail('new claim must reconcile'))
    assert len(s.calls)==1


@pytest.mark.parametrize('change',['revoke','inactive','busy'])
@pytest.mark.parametrize('restart',[False,True])
def test_local_retry_prefers_but_does_not_bind_unavailable_account(setup,monkeypatch,change,restart):
    from contextlib import ExitStack
    from tests.test_on_demand_accounts import busy
    from backend.audit_agent.collection_recovery import Action
    s=setup
    original=s.recovery.record_disposition
    with ExitStack() as stack:
        def after_decision(*args,**kwargs):
            result=original(*args,**kwargs)
            if kwargs['action']==Action.RETRY_CURRENT:
                if change=='revoke':s.auth.unregister_crawler_account(s.ids[0])
                elif change=='inactive':
                    with s.accounts._connect() as db:
                        db.execute("UPDATE crawler_accounts SET status='disabled' WHERE id=?",(s.ids[0],))
                else:stack.enter_context(busy(s.ids[0]))
                if restart:raise RuntimeError('crash after durable retry decision')
            return result
        monkeypatch.setattr(s.recovery,'record_disposition',after_decision)
        read=producer(s,[('browser_start','browser','browser_start','BROWSER_START_FAILED'),SUCCESS])
        if restart:
            with pytest.raises(RuntimeError,match='crash after durable'):
                s.runner.read('w','search',{},read)
            monkeypatch.setattr(s.recovery,'record_disposition',original)
            s.runner=CollectionRecoveryRunner(s.pool,s.recovery,s.health,s.runner.root,s.route,
                s.health.checkpoint,clock_ms=lambda:s.clock[0],sleep=s.pool.sleep)
        assert s.runner.read('w','search',{},read).contents
    assert len(s.calls)==2 and s.calls[0]==s.ids[0] and s.calls[1]!=s.ids[0]
    assert s.recovery.snapshot()['local_retries']==1 and s.recovery.snapshot()['launches']==2


@pytest.mark.parametrize('kind,scope,code',[
    ('exit_changed','shared','PROXY_EXIT_CHANGED'),
    ('cancelled','unknown','CANCELLED'),
    ('execution_lost','unknown','EXECUTION_LOST'),
])
def test_hard_stop_is_global_across_work_and_completed_reads(setup,kind,scope,code):
    s=setup
    with pytest.raises((RecoveryDeferred,CrawlerVerificationError)):
        s.runner.read('w','search',{},producer(s,[(kind,scope,'search',code)]))
    with pytest.raises((RecoveryDeferred,CrawlerVerificationError)):
        s.runner.read('another','search',{},lambda *a:pytest.fail('global hard stop bypassed'))
    with pytest.raises((RecoveryDeferred,CrawlerVerificationError)):s.runner.completed_reads('search')
    assert len(s.calls)==1


def test_missing_legacy_sequence_requires_reconciliation(setup,monkeypatch):
    s=setup
    s.runner.read('w','search',{},producer(s,[SUCCESS]))
    state=s.recovery.snapshot()
    next(iter(state['attempts'].values())).pop('sequence')
    monkeypatch.setattr(s.recovery,'snapshot',lambda:state)
    with pytest.raises(RecoveryDeferred) as error:
        s.runner.read('other','search',{},lambda *a:pytest.fail('legacy chronology inferred'))
    assert error.value.reason=='attempt_sequence_reconciliation_required'


def test_restart_does_not_replace_latest_fixed_exit_stop_with_older_timeout(setup, monkeypatch):
    s = setup
    from backend.audit_agent import collection_recovery_runner as module
    real_decide = module.decide_recovery
    real_uuid4 = module.uuid4
    ids = iter(['f' * 32, 'a' * 32, '0' * 32, 'b' * 32])
    monkeypatch.setattr(module, 'uuid4', lambda: SimpleNamespace(hex=next(ids)))
    decisions = []

    def crash_before_second_decision(failure, context):
        decisions.append(failure.kind.value)
        if len(decisions) == 2:
            raise RuntimeError('offline crash after terminal settle, before decision')
        return real_decide(failure, context)

    monkeypatch.setattr(module, 'decide_recovery', crash_before_second_decision)
    first = producer(s, [
        ('search_timeout', 'unknown', 'homepage', 'PAGE_INITIALIZATION_TIMEOUT'),
        ('exit_changed', 'shared', 'homepage', 'PROXY_EXIT_CHANGED'),
    ])
    with pytest.raises(RuntimeError, match='offline crash'):
        s.runner.read('work', 'search', {'keyword': 'sample'}, first)
    before = s.recovery.snapshot()
    assert len(s.calls) == 2 and s.calls[0] == s.calls[1]
    assert all(a['status'] == 'settled' for a in before['attempts'].values())
    assert before['active_wait'] is None and not before['shared_cooldowns']
    assert list(before['attempts']) == ['0' * 32, 'f' * 32]
    assert decisions == ['search_timeout', 'exit_changed']

    monkeypatch.setattr(module, 'decide_recovery', real_decide)
    monkeypatch.setattr(module, 'uuid4', real_uuid4)
    try:
        result = s.runner.read('work', 'search', {'keyword': 'sample'}, producer(s, [SUCCESS]))
    except RecoveryDeferred:
        assert len(s.calls) == 2
    else:
        pytest.fail(f'fixed-exit hard stop bypassed: calls={s.calls!r}, output={result.contents!r}, launches={s.recovery.snapshot()["launches"]}')


def test_verification_crash_after_isolation_resumes_original_settlement_then_other_account(setup, monkeypatch):
    s = setup
    read = producer(s, [('verification', 'unknown', 'search', 'HTTP_403'), SUCCESS])
    original = s.recovery.finish_read
    monkeypatch.setattr(s.recovery, 'finish_read', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('crash before run settlement')))
    with pytest.raises(RuntimeError, match='crash before run settlement'):
        s.runner.read('w', 'search', {}, read)
    state = s.recovery.snapshot()
    attempt = next(iter(state['attempts'].values()))
    assert attempt['status'] == 'pending'
    assert s.accounts.get(attempt['account_id'])['pause_reason'] == 'ACCOUNT_CHALLENGE'
    assert s.accounts.get_account_operation(attempt['account_operation_token'])['state'] == 'non_auth_error'
    monkeypatch.setattr(s.recovery, 'finish_read', original)
    s.runner = CollectionRecoveryRunner(s.pool, s.recovery, s.health, s.runner.root, s.route,
                                       s.health.checkpoint, clock_ms=lambda:s.clock[0], sleep=s.pool.sleep)
    s.runner.reconcile()
    assert s.runner.read('w', 'search', {}, read).contents
    assert len(s.calls) == 2 and s.calls[0] != s.calls[1]
    assert s.recovery.snapshot()['launches'] == 2


@pytest.mark.parametrize('field', ['progress_id', 'incident_id', 'evidence_ref'])
def test_verification_isolation_proof_rejects_corruption(setup, field):
    from copy import deepcopy
    from backend.audit_agent.collection_recovery import verification_recorded
    from backend.audit_agent.collection_recovery_runner import _key
    s = setup
    s.runner.read('w', 'search', {}, producer(s, [
        ('verification', 'unknown', 'search', 'HTTP_403'), SUCCESS]))
    state = s.recovery.snapshot()
    ident = next(i for i, a in state['attempts'].items() if a['read_result']['receipt']['kind']=='verification')
    assert verification_recorded(state, ident)
    broken = deepcopy(state)
    broken['progress_ids'][_key('verification-isolation', ident)][field] = 'corrupt'
    assert not verification_recorded(broken, ident)
    broken = deepcopy(state)
    broken['progress_ids'][_key('verification-notify', ident, 'complete')][field] = 'corrupt'
    assert not verification_recorded(broken, ident)


def test_issue_only_after_current_prepare_grant(setup, monkeypatch):
    s = setup
    prepare = s.recovery.prepare
    def denied(*args, **kwargs):
        assert not s.issued
        return dict(prepare(*args, **kwargs), launch_allowed=False)
    monkeypatch.setattr(s.recovery, 'prepare', denied)
    with pytest.raises(RecoveryDeferred):
        s.runner.read('term', 'search', {}, producer(s, [SUCCESS]))
    assert s.issued == [] and s.calls == []
