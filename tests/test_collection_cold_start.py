"""Cold recovery schema initialization with real shared-database processes."""
import selectors
import sqlite3
import subprocess
import sys
import time

import pytest

from backend.audit_agent.collection_recovery_store import CollectionRecoveryStore
from tests.test_collection_recovery_store import independent_writer


def tables(path):
    with sqlite3.connect(path) as db:
        return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def test_three_independent_cold_initializers_share_one_database(tmp_path):
    path = tmp_path / 'cold.sqlite3'
    sqlite3.connect(path).close()
    script = '''import sys,time
from backend.audit_agent.collection_recovery_store import CollectionRecoveryStore
print('ready',flush=True)
sys.stdin.readline()
CollectionRecoveryStore.install(sys.argv[1],check=lambda:None,deadline=time.monotonic()+5)
print('installed',flush=True)
'''
    children = [subprocess.Popen([sys.executable, '-c', script, str(path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(3)]
    try:
        for child in children:
            with selectors.DefaultSelector() as selector:
                selector.register(child.stdout, selectors.EVENT_READ)
                assert selector.select(10), 'child did not reach barrier'
            assert child.stdout.readline().strip() == 'ready'
        for child in children:
            child.stdin.write('start\n')
            child.stdin.flush()
        for child in children:
            out, err = child.communicate(timeout=10)
            assert child.returncode == 0, err
            assert out.strip() == 'installed'
    finally:
        for child in children:
            if child.poll() is None:
                child.terminate()
                child.communicate(timeout=5)
    assert tables(path) == {'collection_recovery_runs', 'collection_recovery_receipts'}
    with sqlite3.connect(path) as db:
        assert db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'


def test_cold_install_checks_cancellation_before_writing(tmp_path):
    path = tmp_path / 'cancel.sqlite3'
    sqlite3.connect(path).close()
    def check():
        raise RuntimeError('cancelled')
    with pytest.raises(RuntimeError, match='cancelled'):
        CollectionRecoveryStore.install(path, check=check, deadline=time.monotonic()+1)
    assert not tables(path)


def test_cold_install_busy_is_bounded_and_leaves_no_partial_schema(tmp_path):
    path = tmp_path / 'busy.sqlite3'
    sqlite3.connect(path).close()
    checks = []
    started = time.monotonic()
    with independent_writer(path):
        with pytest.raises(sqlite3.OperationalError):
            CollectionRecoveryStore.install(path, check=lambda: checks.append(True),
                deadline=time.monotonic()+.05)
    assert time.monotonic() - started < 3
    assert checks
    assert not tables(path)
    CollectionRecoveryStore.install(path, check=lambda:None, deadline=time.monotonic()+1)
    assert tables(path) == {'collection_recovery_runs', 'collection_recovery_receipts'}


def test_cold_install_cancellation_during_busy_does_not_retry_schema(tmp_path):
    path = tmp_path / 'cancel-busy.sqlite3'
    sqlite3.connect(path).close()
    calls = []
    def check():
        calls.append(True)
        if len(calls) > 1:
            raise RuntimeError('cancelled while waiting')
    with independent_writer(path):
        with pytest.raises(RuntimeError, match='cancelled while waiting'):
            CollectionRecoveryStore.install(path, check=check, deadline=time.monotonic()+1)
    assert len(calls) > 1
    assert not tables(path)


def setup_schema_runner(tmp_path, deadline=10):
    from types import SimpleNamespace
    from backend.audit_agent.collection_busy_intent import BusyIntentJournal
    path = tmp_path / 'schema.sqlite3'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE investigation_runs(id TEXT PRIMARY KEY,claim_token TEXT,status TEXT)')
        db.execute("INSERT INTO investigation_runs VALUES('run','claim','RUNNING')")
    root = tmp_path / 'reads'
    root.mkdir()
    recovery = CollectionRecoveryStore(path, 'run', 'claim', local_health_check=lambda: None)
    return SimpleNamespace(recovery=recovery, health=SimpleNamespace(deadline=time.monotonic()+deadline),
        check=lambda:None, clock_ms=lambda:int(time.time()*1000),
        busy_intents=BusyIntentJournal(root.resolve(), 'run'))


def test_schema_wait_success_debits_actual_once(tmp_path):
    from backend.audit_agent.collection_recovery import BudgetPlan
    from backend.audit_agent.collection_recovery_setup import install_recovery_schema
    runner = setup_schema_runner(tmp_path)
    writer = independent_writer(runner.recovery.db_path)
    writer.__enter__()
    released = False
    def check():
        nonlocal released
        if runner.busy_intents.read_all() and not released:
            writer.__exit__(None,None,None)
            released = True
    runner.check = check
    try:
        intent, elapsed = install_recovery_schema(runner)
    finally:
        if not released:
            writer.__exit__(None,None,None)
    runner.recovery.freeze('freeze', BudgetPlan(2, ('A','B'), 1))
    runner.recovery.finish_schema_wait(intent, elapsed)
    runner.recovery.finish_schema_wait(intent, elapsed)
    assert 0 < runner.recovery.snapshot()['wait_used_ms'] == elapsed < intent['upper_bound_ms']
    runner.recovery.reconcile_busy_intent(intent)
    assert runner.recovery.snapshot()['wait_used_ms'] == elapsed


def test_schema_wait_process_crash_debits_original_bound_once(tmp_path):
    from backend.audit_agent.collection_recovery import BudgetPlan
    runner = setup_schema_runner(tmp_path)
    script = '''import sys,time
from pathlib import Path
from types import SimpleNamespace
from backend.audit_agent.collection_busy_intent import BusyIntentJournal
from backend.audit_agent.collection_recovery_store import CollectionRecoveryStore
from backend.audit_agent.collection_recovery_setup import install_recovery_schema
s=CollectionRecoveryStore(Path(sys.argv[1]),'run','claim',local_health_check=lambda:None)
class SignalledJournal(BusyIntentJournal):
    def persist(self, value):
        super().persist(value)
        print('DURABLE', flush=True)
        sys.stdin.readline()
r=SimpleNamespace(recovery=s,health=SimpleNamespace(deadline=time.monotonic()+20),check=lambda:None,
    clock_ms=lambda:int(time.time()*1000),
    busy_intents=SignalledJournal(Path(sys.argv[2]),'run'))
install_recovery_schema(r)
'''
    with independent_writer(runner.recovery.db_path):
        child = subprocess.Popen([sys.executable,'-c',script,str(runner.recovery.db_path),
            str(runner.busy_intents.root)],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        try:
            import selectors
            with selectors.DefaultSelector() as ready:
                ready.register(child.stdout, selectors.EVENT_READ)
                assert ready.select(10), 'durable journal handshake timed out'
            assert child.stdout.readline().strip() == 'DURABLE'
            intents = runner.busy_intents.read_all()
            assert len(intents)==1
            child.kill()
            child.communicate(timeout=5)
            assert child.returncode != 0
        finally:
            if child.poll() is None:
                child.kill();child.communicate(timeout=5)
    CollectionRecoveryStore.install(runner.recovery.db_path)
    runner.recovery.freeze('freeze', BudgetPlan(2, ('A','B'), 1))
    for _ in range(2):
        runner.recovery.reconcile_busy_intent(intents[0])
    assert runner.recovery.snapshot()['wait_used_ms'] == intents[0]['upper_bound_ms']
    assert runner.recovery.snapshot()['launches'] == 0


from tests.test_on_demand_accounts import pool_setup
from tests.test_collection_recovery_runner import setup


def test_schema_accounting_contention_has_distinct_durable_wait_event(setup):
    from uuid import uuid4
    from backend.audit_agent.collection_busy_intent import make_intent
    s = setup
    intent = make_intent(s.recovery.run_id, s.recovery.claim_token,
        'schema-install:' + uuid4().hex, s.recovery.fingerprint('schema_install', {}),
        'busy-wait:' + uuid4().hex, 10000)
    s.runner.busy_intents.persist(intent)
    writer = independent_writer(s.recovery.db_path)
    writer.__enter__()
    released = False
    def pause(delay):
        nonlocal released
        if not released:
            time.sleep(.025)
            writer.__exit__(None, None, None)
            released = True
        else:
            time.sleep(delay)
    s.runner.sleep = pause
    try:
        s.runner._write(s.recovery.finish_schema_wait, intent, 7)
    finally:
        if not released:
            writer.__exit__(None, None, None)
    intents = s.runner.busy_intents.read_all()
    assert len(intents) == 2
    assert intent in intents
    assert len({i['event_token'] for i in intents}) == 2
    used = s.recovery.snapshot()['wait_used_ms']
    assert used >= 32
    s.runner._reconcile_busy_intents()
    assert s.recovery.snapshot()['wait_used_ms'] == used
    s.runner._write(s.recovery.finish_schema_wait, intent, 7)
    assert s.recovery.snapshot()['wait_used_ms'] == used
    assert s.recovery.snapshot()['launches'] == 0


def test_restarted_schema_cannot_wait_past_old_unsettled_debt(tmp_path):
    from backend.audit_agent.collection_busy_intent import make_intent, WAIT_CAP_MS
    from backend.audit_agent.collection_recovery_setup import install_recovery_schema
    from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
    runner = setup_schema_runner(tmp_path)
    intent = make_intent('run','old-claim','old-schema','a'*64,'busy-wait:'+'b'*32,WAIT_CAP_MS)
    runner.busy_intents.persist(intent)
    before = runner.busy_intents.read_all()
    with independent_writer(runner.recovery.db_path):
        with pytest.raises(RecoveryDeferred) as caught:
            install_recovery_schema(runner)
    assert caught.value.reason == 'wait_budget_exhausted'
    assert runner.busy_intents.read_all() == before


def test_new_mutation_cannot_sleep_with_exhausted_unsettled_debt(setup):
    from backend.audit_agent.collection_busy_intent import make_intent, WAIT_CAP_MS
    from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
    s = setup
    intent = make_intent(s.recovery.run_id,'old-claim','old-wait','a'*64,
                         'busy-wait:'+'b'*32,WAIT_CAP_MS)
    s.runner.busy_intents.persist(intent)
    s.runner.sleep = lambda seconds: pytest.fail('old debt leaves no wait budget')
    with independent_writer(s.recovery.db_path):
        with pytest.raises(RecoveryDeferred) as caught:
            s.runner._write(s.recovery.record_busy_scan,'new-operation')
    assert caught.value.reason == 'database_mutation_wait_exhausted'
    assert s.recovery.snapshot()['busy_scans'] == 0
