"""Independent-process crash and SQLite contention with inherited offline guard."""
import os
import subprocess
import sys
import sqlite3
from pathlib import Path
import pytest
from backend.audit_agent.crawler_account_store import CrawlerAccountStore
from backend.audit_agent.account_operation_store import guard_account_operations, AccountOperationPending


def run(code, *args):
    return subprocess.Popen([sys.executable, '-c', code, *map(str,args)], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=os.environ.copy())


def test_crashed_owner_pending_survives_new_revision_and_plain_save(tmp_path):
    store = CrawlerAccountStore(tmp_path/'accounts.db')
    a=store.create(platform='dy',display_name='offline')
    store.save_douyin_auth_state(a['id'],'cipher','identity')
    child=run('''import sys, os
from backend.audit_agent.crawler_account_store import CrawlerAccountStore
from backend.audit_agent.account_operation_guard import protected_account_operation
from backend.task_admission import resources
s=CrawlerAccountStore(__import__('pathlib').Path(sys.argv[1]))
with resources.account_lease('dy',sys.argv[2],account_store=s) as ok:
 assert ok
 with protected_account_operation(s,sys.argv[2],token='crash',job_id='j',owner_id='o'):
  print('pending',flush=True)
  sys.stdin.readline()
  os._exit(17)
''',store.db_path,a['id'])
    try:
        assert child.stdout.readline().strip()=='pending'
        child.stdin.write('die\n');child.stdin.flush()
        assert child.wait(timeout=10)==17
    finally:
        if child.poll() is None: child.kill();child.wait()
    store.save_douyin_auth_state(a['id'],'new-cipher','identity')
    assert store.get_account_operation('crash')['state']=='pending'
    with pytest.raises(AccountOperationPending): guard_account_operations(store.db_path,a['id'])


def test_independent_writer_blocks_atomic_auth_then_same_token_resolves(tmp_path):
    store=CrawlerAccountStore(tmp_path/'accounts.db')
    a=store.create(platform='dy',display_name='offline')
    store.save_douyin_auth_state(a['id'],'cipher','identity')
    store.begin_account_operation(a['id'],'token',job_id='j',owner_id='o')
    child=run('''import sys,sqlite3
with sqlite3.connect(sys.argv[1]) as db:
 db.execute('BEGIN IMMEDIATE')
 print('locked',flush=True)
 sys.stdin.readline()
''',store.db_path)
    try:
        assert child.stdout.readline().strip()=='locked'
        with pytest.raises(sqlite3.OperationalError): store.settle_account_operation('token',outcome='auth_failed')
        assert store.get_account_operation('token')['state']=='pending'
        assert store.get(a['id'])['status']=='active'
        child.stdin.write('done\n');child.stdin.flush()
        assert child.wait(timeout=10)==0
    finally:
        if child.poll() is None: child.kill();child.wait()
    assert store.settle_account_operation('token',outcome='auth_failed')['state']=='auth_failed'
    assert store.get(a['id'])['status']=='expired'


def test_stop_proof_rejects_unlocked_same_inode_handle(tmp_path, monkeypatch):
    from backend.task_admission import resources
    from backend.audit_agent.account_operation_store import AccountOperationStore, AccountOperationConflict
    from backend.audit_agent.crawler_login_operation_store import CrawlerLoginOperationStore
    from backend.audit_agent.auth_state_cipher import AuthStateCipher
    monkeypatch.setattr(resources.settings, 'crawler_browser_profile_root', tmp_path/'profiles')
    monkeypatch.setattr(resources.settings, 'crawler_camoufox_state_root', tmp_path/'browsers')
    monkeypatch.setattr(resources.settings, 'request_scheduler_db', tmp_path/'routes.db')
    store = CrawlerAccountStore(tmp_path/'account.db')
    account = store.create(platform='dy', display_name='offline')
    store.save_douyin_auth_state(account['id'], 'cipher', 'identity')
    store.begin_account_operation(account['id'], 'unknown', job_id='job', owner_id='owner')
    operations = CrawlerLoginOperationStore(store, AuthStateCipher('offline-key'))
    login = operations.begin(account_id=account['id'], owner_user_id='owner', application_session_id='s',
        owner_token_hash='owner', request_key_hash='login', request_fingerprint='login')
    path = resources.account_lock_path('dy', account['id'])
    path.parent.mkdir(parents=True, exist_ok=True)
    child = subprocess.Popen([sys.executable, '-c',
        "import fcntl,sys; f=open(sys.argv[1],'a+b'); fcntl.flock(f,fcntl.LOCK_EX); print('held',flush=True); sys.stdin.read()", str(path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == 'held'
        with path.open('a+b') as unlocked:
            with pytest.raises(AccountOperationConflict):
                AccountOperationStore(store).record_stopped(account['id'], login['id'], unlocked)
    finally:
        child.communicate('', timeout=5)
        assert child.returncode == 0
