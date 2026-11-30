"""Native SQLite DELETE COMMIT contention with an independent reader process."""
from contextlib import contextmanager
import selectors
import sqlite3
import subprocess
import sys
import time

import pytest

from tests.test_on_demand_accounts import pool_setup
from tests.test_collection_recovery_runner import setup, producer, SUCCESS
from backend.audit_agent.collection_recovery_store import RecoveryCommitBusy, RecoveryCommitUnknown


@contextmanager
def independent_reader(path):
    script = '''import sqlite3,sys
d=sqlite3.connect(sys.argv[1],timeout=0)
d.execute('BEGIN')
d.execute('SELECT * FROM collection_recovery_runs').fetchall()
print('READY',flush=True)
sys.stdin.readline()
d.rollback();d.close()
'''
    child = subprocess.Popen([sys.executable, '-c', script, str(path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        with selectors.DefaultSelector() as ready:
            ready.register(child.stdout, selectors.EVENT_READ)
            assert ready.select(5)
        assert child.stdout.readline().strip() == 'READY'
        yield child
    finally:
        if child.poll() is None:
            child.communicate('\n', timeout=5)
        assert child.returncode == 0


def delete_mode(s):
    with sqlite3.connect(s.recovery.db_path) as db:
        assert db.execute('PRAGMA journal_mode=DELETE').fetchone()[0] == 'delete'


def test_native_commit_busy_proof_preserves_token_and_single_debit(setup):
    s = setup
    delete_mode(s)
    with independent_reader(s.recovery.db_path):
        with pytest.raises(RecoveryCommitBusy) as caught:
            s.recovery.record_busy_scan('same-token')
        # Writer reservation was released, even while original reader remains.
        db = sqlite3.connect(s.recovery.db_path, timeout=0)
        db.execute('BEGIN IMMEDIATE')
        db.rollback(); db.close()
    proof = caught.value
    assert proof.phase == 'commit_busy_rolled_back_closed'
    assert s.recovery.snapshot()['busy_scans'] == 0
    assert proof.retry(25)['busy_scans'] == 1
    assert proof.retry(25)['replayed']
    assert s.recovery.snapshot()['wait_used_ms'] == 25


@pytest.mark.parametrize('operation', ['finish_read', 'wait'])
def test_native_reader_release_resumes_original_mutation_once(setup, monkeypatch, operation):
    s = setup
    delete_mode(s)
    original = getattr(s.recovery, operation)
    reader = independent_reader(s.recovery.db_path)
    entered = False
    released = False
    def write(*args, **kwargs):
        nonlocal entered
        if not entered:
            reader.__enter__()
            entered = True
        return original(*args, **kwargs)
    def sleep(delay):
        nonlocal released
        if not released:
            time.sleep(.03)
            reader.__exit__(None, None, None)
            released = True
    monkeypatch.setattr(s.recovery, operation, write)
    s.runner.sleep = sleep
    try:
        if operation == 'finish_read':
            result = s.runner.read('work', 'search', {}, producer(s, [SUCCESS]))
            assert result.contents == [{'id': 'one'}]
            s.runner.read('work', 'search', {}, lambda *a: pytest.fail('search must not repeat'))
            assert len(s.calls) == 1
        else:
            s.runner.wait_for_resume('account_pool')
            assert s.calls == []
        state = s.recovery.snapshot()
        assert state['active_wait'] is None
        assert state['wait_used_ms'] >= 25
    finally:
        if entered and not released:
            reader.__exit__(None, None, None)


def test_commit_busy_cleanup_failure_has_no_retry_capability(setup, monkeypatch):
    s = setup
    delete_mode(s)
    connect = sqlite3.connect
    class Connection:
        def __init__(self, *args, **kwargs): self.db = connect(*args, **kwargs)
        def __getattr__(self, name): return getattr(self.db, name)
        def close(self):
            self.db.close()
            raise sqlite3.OperationalError('unconfirmed close')
    with independent_reader(s.recovery.db_path), monkeypatch.context() as patch:
        patch.setattr(sqlite3, 'connect', Connection)
        with pytest.raises(RecoveryCommitUnknown) as caught:
            s.recovery.record_busy_scan('same-token')
    assert not hasattr(caught.value, 'retry')
    assert caught.value.phase == 'cleanup'


def test_native_commit_busy_crash_keeps_wait_debt_without_replaying(setup):
    from types import SimpleNamespace
    from backend.audit_agent.collection_recovery_runner import CollectionRecoveryRunner
    s = setup
    delete_mode(s)
    script = '''import sys,time
from types import SimpleNamespace
from backend.audit_agent.collection_recovery_store import CollectionRecoveryStore
from backend.audit_agent.collection_recovery_runner import CollectionRecoveryRunner
store=CollectionRecoveryStore(sys.argv[1],'run',sys.argv[3],local_health_check=lambda:None)
def check():
 print('JOURNALED',flush=True)
 sys.stdin.readline()
r=CollectionRecoveryRunner(None,store,SimpleNamespace(deadline=time.monotonic()+5),sys.argv[2],None,check)
r._write(store.record_busy_scan,'original-crash-token')
'''
    with independent_reader(s.recovery.db_path):
        child = subprocess.Popen([sys.executable, '-c', script, str(s.recovery.db_path),
            str(s.runner.root), s.recovery.claim_token], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            with selectors.DefaultSelector() as ready:
                ready.register(child.stdout, selectors.EVENT_READ)
                assert ready.select(10)
            assert child.stdout.readline().strip() == 'JOURNALED'
            assert s.runner.busy_intents.read_all()
            child.kill()
            child.communicate(timeout=5)
        finally:
            if child.poll() is None:
                child.kill(); child.communicate(timeout=5)
    expected = sum(i['upper_bound_ms'] for i in s.runner.busy_intents.read_all())
    assert 0 < expected <= 5000
    for _ in range(2):
        runner = CollectionRecoveryRunner(None,s.recovery,
            SimpleNamespace(deadline=time.monotonic()+30),s.runner.root,None,lambda:None)
        runner._reconcile_busy_intents()
        assert s.recovery.snapshot()['wait_used_ms'] == expected
        assert s.recovery.snapshot()['busy_scans'] == 0
