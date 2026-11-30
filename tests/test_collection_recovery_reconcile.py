"""Private offline artifacts and actual account DB/flock takeover boundaries."""
import json
import os
import subprocess
import sys
from dataclasses import asdict

import pytest

from tests.test_collection_recovery_runner import setup
from tests.test_on_demand_accounts import pool_setup
from backend.audit_agent.collection_recovery_reconcile import reconcile_pending
from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
from backend.audit_agent.crawler_read_operation import ReadIdentity
from backend.audit_agent.collection_recovery import Effect
from backend.audit_agent.on_demand_accounts import account_auth_generation
from backend.task_admission.resources import account_lock_path, file_lease


def pending(s, kind='empty'):
    account=s.accounts.get(s.ids[0])
    token='original-token'
    s.accounts.begin_account_operation(account['id'], token, job_id=s.pool.job_id,
        owner_id=s.owners[0], begin_nonce='original-nonce')
    binding=s.recovery.bind_work('bind',work_id='work',descriptor={'phase':'search','input':{}})
    s.recovery.prepare('attempt',account_id=account['id'],auth_generation=account_auth_generation(account),
        route_id='route-original',incident_id='work',phase='search',effect=Effect.READ,now_ms=1000,
        work_id='work',payload_hash=binding['payload_hash'],account_operation_token=token)
    directory=s.runner.root/'attempt'; directory.mkdir()
    receipt=dict(version=1,identity=asdict(ReadIdentity(token,account['id'],'search','attempt',binding['payload_hash'])),
        status='success' if kind=='empty' else 'failed',kind=kind,
        scope='account' if kind=='auth_invalid' else 'unknown',code='ACCOUNT_AUTH_INVALID' if kind=='auth_invalid' else 'READ_COMPLETE',
        cleanup_complete=True,producer_phase='search',internal_startup_retries=0,effect='read')
    terminal=directory/'terminal.json';terminal.write_text(json.dumps(receipt));terminal.chmod(0o600)
    envelope=dict(work_id='work',payload_hash=binding['payload_hash'],account_id=account['id'],attempt_id='attempt',
        route_id='route-original',exit_id='192.0.2.1',exit_generation=1,delivery_pending=False,
        output=dict(platform='dy',contents=[],comments=[],output_dir=str(directory)))
    (directory/'result.json').write_text(json.dumps(envelope))
    return directory,token


@pytest.mark.parametrize('kind',['empty','auth_invalid'])
def test_original_result_settles_account_once_preserves_pending_run_budget(setup,kind):
    s=setup; directory,token=pending(s,kind)
    before=s.recovery.snapshot()
    proven=reconcile_pending(s.runner)
    assert proven[0][0]=='attempt'
    assert proven[0][1]['status']=='pending'
    assert s.accounts.get_account_operation(token)['state']==('auth_failed' if kind=='auth_invalid' else 'completed')
    assert reconcile_pending(s.runner)==proven
    assert s.recovery.snapshot()['launches']==before['launches']==1


@pytest.mark.parametrize('fault',['missing','media','identity','unknown','hash'])
def test_uncertain_artifact_never_settles(setup,fault):
    s=setup; directory,token=pending(s)
    path=directory/'result.json'; value=json.loads(path.read_text())
    if fault=='missing':path.unlink()
    elif fault=='media':value['delivery_pending']=True;path.write_text(json.dumps(value))
    elif fault=='identity':value['account_id']='other';path.write_text(json.dumps(value))
    elif fault=='unknown':
        path=directory/'terminal.json'; value=json.loads(path.read_text());value.update(kind='unknown_result',status='failed',effect='mutation');path.write_text(json.dumps(value))
    else:
        import hashlib
        receipt=json.loads((directory/'terminal.json').read_text())
        s.recovery.record_read_result('prior','attempt',receipt=receipt,output_ref=str(path),output_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        path.write_text(path.read_text()+' ')
    with pytest.raises(RecoveryDeferred):reconcile_pending(s.runner)
    assert s.accounts.get_account_operation(token)['state']=='pending'


def test_independent_owner_fd_blocks_until_actual_exit(setup):
    s=setup;directory,token=pending(s)
    lock=account_lock_path('dy',s.ids[0]);lock.parent.mkdir(parents=True,exist_ok=True)
    child=subprocess.Popen([sys.executable,'-c',
        'import fcntl,sys; f=open(sys.argv[1],"a+b");fcntl.flock(f,fcntl.LOCK_EX);print("locked",flush=True);sys.stdin.read()',str(lock)],
        stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True)
    try:
        assert child.stdout.readline().strip()=='locked'
        with pytest.raises(RecoveryDeferred):reconcile_pending(s.runner)
        assert s.accounts.get_account_operation(token)['state']=='pending'
    finally:
        child.communicate('',timeout=5)
    assert reconcile_pending(s.runner)


def test_existing_scheduler_fd_permits_only_stopped_maintenance(setup):
    s=setup;pending(s)
    with file_lease(account_lock_path('dy',s.ids[0])) as acquired:
        assert acquired
        assert reconcile_pending(s.runner)


def test_unregistered_route_never_recovered_from_dead_pid_or_terminal(setup):
    import sqlite3
    from backend.task_admission.resources import settings
    s=setup;_,token=pending(s)
    with sqlite3.connect(settings.request_scheduler_db) as db:
        db.execute('CREATE TABLE route_operations(account_id TEXT,state TEXT,child_pgid INTEGER)')
        db.execute('INSERT INTO route_operations VALUES(?,?,NULL)',(s.ids[0],'active'))
    with pytest.raises(RecoveryDeferred):reconcile_pending(s.runner)
    assert s.accounts.get_account_operation(token)['state']=='pending'
    with file_lease(account_lock_path('dy',s.ids[0])):
        with pytest.raises(RecoveryDeferred):reconcile_pending(s.runner)


def test_auth_generation_change_preserves_original_pending(setup):
    s=setup;_,token=pending(s,'auth_invalid')
    with s.accounts._connect() as db:
        db.execute('UPDATE crawler_accounts SET auth_state_revision=auth_state_revision+1 WHERE id=?',(s.ids[0],))
    with pytest.raises(RecoveryDeferred):reconcile_pending(s.runner)
    assert s.accounts.get_account_operation(token)['state']=='pending'


def test_account_sqlite_busy_is_bounded_and_preserves_pending(setup):
    s=setup;_,token=pending(s)
    with s.accounts._connect() as db:
        db.execute('BEGIN IMMEDIATE')
        with pytest.raises(RecoveryDeferred):reconcile_pending(s.runner)
    assert s.accounts.get_account_operation(token)['state']=='pending'
    assert reconcile_pending(s.runner)


def test_disabled_account_does_not_block_safe_maintenance(setup):
    s=setup;_,token=pending(s)
    # Current task authority remains valid; the original account is disabled.
    with s.accounts._connect() as db:
        db.execute("UPDATE crawler_accounts SET status='disabled' WHERE id=?",(s.ids[0],))
    assert reconcile_pending(s.runner)
    assert s.accounts.get_account_operation(token)['state']=='completed'


def test_persisted_s5_read_result_does_not_require_new_terminal_file(setup):
    import hashlib
    s=setup;directory,token=pending(s)
    path=directory/'result.json'
    receipt=json.loads((directory/'terminal.json').read_text())
    s.recovery.record_read_result('prior','attempt',receipt=receipt,output_ref=str(path),output_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    (directory/'terminal.json').unlink()
    assert reconcile_pending(s.runner)
    assert s.accounts.get_account_operation(token)['state']=='completed'


def test_verification_without_notification_remains_pending(setup):
    s=setup;directory,token=pending(s)
    path=directory/'terminal.json';receipt=json.loads(path.read_text())
    receipt.update(status='failed',kind='verification',scope='account',code='PLATFORM_VERIFICATION_REQUIRED')
    path.write_text(json.dumps(receipt))
    with pytest.raises(RecoveryDeferred) as caught:reconcile_pending(s.runner)
    assert caught.value.reason=='verification_delivery_pending'
    assert s.accounts.get_account_operation(token)['state']=='pending'


@pytest.mark.parametrize('empty', [False, True])
@pytest.mark.parametrize('persisted', [False, True])
def test_new_output_metadata_survives_interruption_before_settlement(setup, empty, persisted):
    import hashlib
    from backend.audit_agent.collection_recovery_runner import _key
    from tests.test_collection_recovery_runner import producer, SUCCESS
    s = setup
    directory, token = pending(s)
    path = directory / 'result.json'
    value = json.loads(path.read_text())
    value['empty_policy'] = 'retry_v1'
    value['output']['contents'] = [] if empty else [{'aweme_id':'confirmed'}]
    path.write_text(json.dumps(value))
    if persisted:
        s.recovery.record_read_result(_key('result', 'attempt'), 'attempt',
            receipt=json.loads((directory/'terminal.json').read_text()), output_ref=str(path),
            output_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    s.runner.reconcile()
    state = s.recovery.snapshot()
    assert state['attempts']['attempt']['status'] == 'settled'
    assert state['attempts']['attempt']['read_result']['empty_output'] is empty
    assert state['launches'] == 1
    s.runner.reconcile()
    if not empty:
        assert s.runner.read('work', 'search', {}, producer(s, [SUCCESS])).contents == [{'aweme_id':'confirmed'}]
        assert not s.calls
    else:
        assert s.runner.completed_reads('search') == []
    assert s.accounts.get_account_operation(token)['state'] == 'completed'
