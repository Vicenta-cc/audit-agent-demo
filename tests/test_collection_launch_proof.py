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


@pytest.mark.parametrize('mode', ['busy', 'rollback_failed', 'rollback_incomplete', 'close_failed', 'commit_lost', 'commit_busy', 'non_native'])
def test_launch_transaction_only_proves_precommit_native_busy(tmp_path, monkeypatch, mode):
    store = AdmissionStore(tmp_path/'control.db', enabled=False)
    with store.connect() as db:
        store.reserve(db, owner='owner', task_id='run', kind='investigation', key='key', payload={}, job_id='job')
    store.start('run', 'claim')
    class Connection(sqlite3.Connection):
        def execute(self, sql, *args):
            result = super().execute(sql, *args)
            if sql.startswith("UPDATE task_admissions SET collection_phase") and mode not in {'commit_lost', 'commit_busy'}:
                raise sqlite3.OperationalError('database is locked') if mode == 'non_native' else busy()
            return result
        def commit(self):
            if mode == 'commit_busy':
                raise busy()
            super().commit()
            if mode == 'commit_lost':
                raise sqlite3.OperationalError('lost commit response')
        def rollback(self):
            if mode == 'rollback_failed':
                raise RuntimeError('rollback failed')
            if mode != 'rollback_incomplete':
                super().rollback()
        def close(self):
            super().close()
            if mode == 'close_failed':
                raise RuntimeError('close failed')
    def connect(**kw):
        db = sqlite3.connect(store.db_path, factory=Connection)
        db.row_factory = sqlite3.Row
        return db
    monkeypatch.setattr(store, 'connect', connect)
    with pytest.raises(Exception) as caught:
        store.collection_launch('run', 'claim')
    assert isinstance(caught.value, CollectionLaunchUncommitted) == (mode == 'busy')
    with sqlite3.connect(store.db_path) as db:
        phase = db.execute("SELECT collection_phase FROM task_admissions WHERE task_id='run'").fetchone()[0]
        assert (phase == 'MAY_HAVE_STARTED') == (mode == 'commit_lost')


def test_real_native_busy_rolls_back_closes_and_does_not_write(tmp_path, monkeypatch):
    store = AdmissionStore(tmp_path/'control.db', enabled=False)
    raw = sqlite3.connect(store.db_path, timeout=0)
    monkeypatch.setattr(store, 'connect', lambda **kw: raw)
    with sqlite3.connect(store.db_path) as blocker:
        blocker.execute('BEGIN IMMEDIATE')
        with pytest.raises(CollectionLaunchUncommitted):
            store.collection_launch('run', 'claim')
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


@pytest.mark.parametrize('stage', ['pragma', 'attach'])
def test_admission_connection_setup_failure_closes(tmp_path, monkeypatch, stage):
    store = AdmissionStore(tmp_path/'control.db', enabled=False)
    store.enabled = True
    store.auth_db = tmp_path/'auth.db'
    closed = []
    class BrokenSetup:
        def execute(self, sql, *args):
            if sql.startswith('PRAGMA' if stage == 'pragma' else 'ATTACH'):
                raise sqlite3.OperationalError('setup failure')
        def close(self):
            closed.append(True)
    monkeypatch.setattr(sqlite3, 'connect', lambda *a, **kw: BrokenSetup())
    with pytest.raises(sqlite3.OperationalError, match='setup failure'):
        store.connect()
    assert closed == [True]


@pytest.mark.parametrize('cleanup', ['clean', 'rollback_failed', 'close_failed'])
def test_launch_helper_deadline_exhaustion_proof_requires_closed_attempt(tmp_path, monkeypatch, cleanup):
    import time
    from backend.investigation_creation.execution_health import health_context
    from tests.test_sql_transaction import Health
    store = AdmissionStore(tmp_path/'control.db', enabled=False)
    attempts = []
    class Connection(sqlite3.Connection):
        def rollback(self):
            super().rollback()
            if cleanup == 'rollback_failed':
                raise RuntimeError('rollback failed')
        def close(self):
            super().close()
            if cleanup == 'close_failed':
                raise RuntimeError('close failed')
    def connect(**kwargs):
        attempts.append(1)
        return sqlite3.connect(store.db_path, timeout=0, factory=Connection)
    monkeypatch.setattr(store, 'connect', connect)
    health = Health()
    health.deadline = time.monotonic() + .025
    with sqlite3.connect(store.db_path) as blocker:
        blocker.execute('BEGIN IMMEDIATE')
        with health_context(health), pytest.raises(Exception) as caught:
            store.collection_launch('run', 'claim')
    assert isinstance(caught.value, CollectionLaunchUncommitted) == (cleanup == 'clean')
    assert len(attempts) >= 1
    if cleanup != 'clean':
        assert len(attempts) == 1
