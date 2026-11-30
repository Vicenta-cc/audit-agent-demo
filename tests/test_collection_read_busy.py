"""Closed SQLite reads retry without replaying business or granting a new budget."""
from contextlib import contextmanager
import selectors
import subprocess
import sys
import time
import pytest
from tests.test_on_demand_accounts import pool_setup
from tests.test_collection_recovery_runner import setup
from tests.test_collection_commit_busy import delete_mode
from backend.audit_agent.collection_recovery_runner import RecoveryDeferred


@contextmanager
def exclusive(path):
    script = '''import sqlite3,sys
d=sqlite3.connect(sys.argv[1],timeout=0)
d.execute('BEGIN EXCLUSIVE')
print('READY',flush=True)
sys.stdin.readline()
d.rollback();d.close()
'''
    child = subprocess.Popen([sys.executable, '-c', script, str(path)], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        with selectors.DefaultSelector() as ready:
            ready.register(child.stdout, selectors.EVENT_READ)
            assert ready.select(5)
        assert child.stdout.readline().strip() == 'READY'
        yield
    finally:
        child.communicate('\n', timeout=5)
        assert child.returncode == 0


@pytest.mark.parametrize('method', ['snapshot', 'receipt'])
def test_exclusive_reader_budget_unavailable_defers_without_sleep(setup, method):
    s = setup
    delete_mode(s)
    s.runner.sleep = lambda delay: pytest.fail('budget unreadable grants no sleep')
    with exclusive(s.recovery.db_path):
        with pytest.raises(RecoveryDeferred) as caught:
            getattr(s.recovery, method)(*(() if method == 'snapshot' else ('token', 'hash')))
    assert caught.value.reason == 'database_read_budget_unavailable'
    assert s.runner.busy_intents.read_all() == []
    assert s.recovery.snapshot()['wait_used_ms'] == 0


@pytest.mark.parametrize('method', ['snapshot', 'receipt'])
def test_transient_exclusive_read_resumes_and_returns_post_debit_state(setup, monkeypatch, method):
    s = setup
    delete_mode(s)
    s.recovery.record_busy_scan('original')
    original = s.recovery._state
    calls = []
    def collide(db):
        calls.append(True)
        if len(calls) == 1:
            with exclusive(s.recovery.db_path):
                return original(db)
        return original(db)
    monkeypatch.setattr(s.recovery, '_state', collide)
    s.runner.sleep = lambda delay: time.sleep(.025)
    result = getattr(s.recovery, method)(*(() if method == 'snapshot' else (
        'original', s.recovery.fingerprint('busy_scan', {}))))
    state = s.recovery.snapshot()
    assert state['busy_scans'] == 1 and state['wait_used_ms'] >= 20
    assert len(s.runner.busy_intents.read_all()) == 1
    if method == 'snapshot':
        assert result['wait_used_ms'] == state['wait_used_ms']
    else:
        assert result['busy_scans'] == 1 and result['replayed']
    used = state['wait_used_ms']
    s.runner._reconcile_busy_intents()
    assert s.recovery.snapshot()['wait_used_ms'] == used


def test_read_wait_active_time_is_not_double_charged(setup):
    from backend.audit_agent.collection_busy_intent import make_intent
    s = setup
    s.recovery.wait('active', event='begin', now_ms=1000, reason='account_pool')
    intent = make_intent('run', 'claim', 'read-original', 'a'*64, 'busy-wait:'+'a'*32, 1000)
    s.recovery.finish_read_wait(intent, 30)
    s.recovery.wait('checkpoint', event='checkpoint', now_ms=1050, reason='account_pool')
    assert s.recovery.snapshot()['wait_used_ms'] == 50
    s.recovery.finish_read_wait(intent, 30)
    assert s.recovery.snapshot()['wait_used_ms'] == 50


def test_unacknowledged_read_wait_debt_cannot_receive_another_window(setup, monkeypatch):
    from backend.audit_agent.collection_busy_intent import make_intent
    s = setup
    delete_mode(s)
    intent = make_intent('run', 'claim', 'read-original', 'a'*64, 'busy-wait:'+'a'*32, 3600000)
    s.runner.busy_intents.persist(intent)
    original = s.recovery._state
    calls = []
    def collide(db):
        calls.append(True)
        if len(calls) == 1:
            with exclusive(s.recovery.db_path):
                return original(db)
        return original(db)
    monkeypatch.setattr(s.recovery, '_state', collide)
    s.runner.sleep = lambda delay: pytest.fail('previous debt exhausts budget')
    with pytest.raises(RecoveryDeferred) as caught:
        s.recovery.snapshot()
    assert caught.value.reason == 'wait_budget_exhausted'
    assert caught.value.recovery_runner is s.runner
    assert len(s.runner.busy_intents.read_all()) == 1


def test_mutation_busy_then_budget_busy_never_grants_sleep(setup, monkeypatch):
    from tests.test_cleanup_renewal_isolation import independent_writer
    import sqlite3
    s = setup
    s.runner.sleep = lambda delay: pytest.fail('budget unreadable')
    def locked(*args, **kwargs):
        error = sqlite3.OperationalError('locked')
        error.sqlite_errorcode = sqlite3.SQLITE_BUSY
        raise error
    monkeypatch.setattr(s.recovery, 'remaining_wait_ms', locked)
    with independent_writer(s.recovery.db_path):
        with pytest.raises(RecoveryDeferred) as caught:
            s.runner._write(s.recovery.record_busy_scan, 'same')
    assert caught.value.reason == 'database_read_budget_unavailable'
    assert s.recovery.snapshot()['busy_scans'] == 0
