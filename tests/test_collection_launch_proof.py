"""Private SQLite failure injection and original READ owner no-spawn evidence."""
from contextlib import contextmanager
from types import SimpleNamespace
import sqlite3

import pytest

from backend.task_admission.store import AdmissionStore, CollectionLaunchUncommitted
from backend.audit_agent.collection_recovery import Outcome
from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
from backend.audit_agent.crawler_read_operation import current_read_operation
from backend.audit_agent.crawler_route import CollectionRouteError
from test_collection_recovery_runner import setup, producer, SUCCESS
from tests.test_on_demand_accounts import pool_setup


def busy():
    error = sqlite3.OperationalError('database is locked')
    error.sqlite_errorcode = sqlite3.SQLITE_BUSY
    return error


@pytest.mark.parametrize('mode', ['busy', 'rollback_failed', 'close_failed', 'commit_lost', 'commit_busy', 'non_native'])
def test_launch_transaction_only_proves_precommit_native_busy(tmp_path, monkeypatch, mode):
    store = AdmissionStore(tmp_path/'control.db', enabled=False)
    raw = sqlite3.connect(store.db_path)
    raw.execute('CREATE TABLE marker(value TEXT)')
    raw.commit()
    class Connection:
        def commit(self):
            if mode == 'commit_busy':
                raise busy()
            raw.commit()
            if mode == 'commit_lost':
                raise sqlite3.OperationalError('lost commit response')
        def rollback(self):
            if mode == 'rollback_failed':
                raise RuntimeError('rollback failed')
            raw.rollback()
        def close(self):
            raw.close()
            if mode == 'close_failed':
                raise RuntimeError('close failed')
    monkeypatch.setattr(store, 'connect', lambda **kw: Connection())
    with pytest.raises(Exception) as caught:
        with store._collection_launch_transaction('run', 'claim', {'operation_token':'op'}, typed=True):
            raw.execute("INSERT INTO marker VALUES('written')")
            if mode not in {'commit_lost', 'commit_busy'}:
                raise sqlite3.OperationalError('database is locked') if mode == 'non_native' else busy()
    assert isinstance(caught.value, CollectionLaunchUncommitted) == (mode == 'busy')
    with sqlite3.connect(store.db_path) as db:
        assert db.execute('SELECT count(*) FROM marker').fetchone()[0] == (mode == 'commit_lost')


def test_real_native_busy_rolls_back_closes_and_does_not_write(tmp_path, monkeypatch):
    store = AdmissionStore(tmp_path/'control.db', enabled=False)
    raw = sqlite3.connect(store.db_path, timeout=0)
    monkeypatch.setattr(store, 'connect', lambda **kw: raw)
    with sqlite3.connect(store.db_path) as blocker:
        blocker.execute('BEGIN IMMEDIATE')
        with pytest.raises(CollectionLaunchUncommitted):
            with store._collection_launch_transaction('run', 'claim', {}, typed=True) as db:
                db.execute('BEGIN IMMEDIATE')
    with pytest.raises(sqlite3.ProgrammingError):
        raw.execute('SELECT 1')


@pytest.mark.parametrize('mode', ['clean', 'wrong_attempt', 'wrong_route', 'wrong_claim', 'popen_entered', 'close_unknown'])
def test_current_launch_proof_requires_exact_owner_and_clean_route(setup, mode):
    s = setup
    success = producer(s, [SUCCESS])
    original_route = s.runner.route_factory
    @contextmanager
    def route(account):
        with original_route(account) as bundle:
            bundle.snapshot.account_id = account
            yield bundle
            if mode == 'close_unknown':
                raise RuntimeError('route drain unknown')
    s.runner.route_factory = route
    entered = []
    def read(claimed, route, directory):
        entered.append(claimed.account['id'])
        if len(entered) > 1:
            return success(claimed, route, directory)
        operation = current_read_operation()
        error = CollectionLaunchUncommitted(s.health.run_id, s.health.claim_token,
            {'operation_token': operation.identity.operation_token, 'account_id':operation.identity.account_id})
        operation.register_uncommitted_launch(error, route=route, health=s.health)
        if mode == 'wrong_attempt':
            error = CollectionLaunchUncommitted(s.health.run_id, s.health.claim_token, error.operation_identity)
        if mode == 'wrong_route':
            operation._launch_uncommitted = (error, 'other', s.health.run_id, s.health.claim_token)
        if mode == 'wrong_claim':
            operation._launch_uncommitted = (error, route.snapshot.operation_id, s.health.run_id, 'other')
        if mode == 'popen_entered':
            operation._popen_entered = True
        raise error
    if mode == 'clean':
        assert s.runner.read('work', 'search', {}, read).contents == [{'id':'one'}]
        assert entered == [s.ids[0], s.ids[0]]
        state = s.recovery.snapshot()
        assert state['auth_failures'] == 0 and state['launches'] == 2
        assert [a['outcome'] for a in state['attempts'].values()].count(Outcome.NOT_STARTED.value) == 1
    else:
        with pytest.raises(Exception):
            s.runner.read('work', 'search', {}, read)
        assert len(entered) == 1
        assert all(a.get('outcome') != Outcome.NOT_STARTED.value for a in s.recovery.snapshot()['attempts'].values())


def test_issue_refusal_before_read_settles_but_does_not_replay(setup, monkeypatch):
    s = setup
    error = CollectionRouteError('PROXY_EXPIRED')
    def reject(route):
        raise error
    monkeypatch.setattr('backend.audit_agent.crawler_route.issue_route_execution', reject)
    with pytest.raises(CollectionRouteError) as caught:
        s.runner.read('work', 'search', {}, lambda *a: pytest.fail('READ must not run'))
    assert caught.value is error
    attempt, = s.recovery.snapshot()['attempts'].values()
    assert attempt['outcome'] == Outcome.NOT_STARTED.value
    assert s.recovery.snapshot()['auth_failures'] == 0
