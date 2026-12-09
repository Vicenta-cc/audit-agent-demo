"""Offline reservation/issue boundary, using only temporary account stores."""
from contextlib import closing
import sqlite3
import time

import pytest

from backend.audit_agent import crawler_route as app
from backend.task_admission.resources import ResourceBusy
from test_camoufox_direct_route import direct  # noqa: F401
from test_route_capacity_admission import capacity  # noqa: F401
from tests.test_on_demand_accounts import pool_setup  # noqa: F401


def reserve(capacity):
    accounts, entries = capacity
    return app.reserve_route_execution(entries[0]['id'], 'job', 'owner', account_store=accounts)


def test_reservation_freezes_identity_without_business_authority(capacity):
    with closing(reserve(capacity)) as bundle:
        frozen = bundle.snapshot
        assert frozen.operation_id and frozen.observed_exit_ip
        with sqlite3.connect(frozen.scheduler_db_path) as db:
            assert db.execute('SELECT count(*) FROM route_operations').fetchone() == (0,)
        with app.route_execution_context(bundle):
            for use in (lambda: app.prepare_collection_child(bundle), lambda: app._asset_helper(bundle)):
                with pytest.raises(ResourceBusy):
                    use()
            with pytest.raises(ResourceBusy), bundle.borrow():
                pass
        app.issue_route_execution(bundle)
        assert bundle.snapshot == frozen
        with bundle.borrow():
            pass
        with sqlite3.connect(frozen.scheduler_db_path) as db:
            assert db.execute('SELECT state FROM route_operations').fetchone() == ('issued',)


def test_ticket_clock_starts_at_issue_after_slow_prepare(capacity, monkeypatch):
    with closing(reserve(capacity)) as bundle:
        now = time.time() + 180
        monkeypatch.setattr(app.time, 'time', lambda: now)
        app.issue_route_execution(bundle)
        with sqlite3.connect(bundle.snapshot.scheduler_db_path) as db:
            assert db.execute('SELECT expires_at FROM route_operations').fetchone() == (now + 300,)


def test_reservation_close_releases_admission_without_route_record(capacity):
    bundle = reserve(capacity)
    snapshot = bundle.snapshot
    assert bundle.close() is True
    with sqlite3.connect(snapshot.scheduler_db_path) as db:
        assert db.execute('SELECT count(*) FROM route_operations').fetchone() == (0,)
    with closing(reserve(capacity)):
        pass


def test_issue_rechecks_execution_and_never_grants_on_failure(capacity):
    with closing(reserve(capacity)) as bundle:
        class Lost:
            def checkpoint(self):
                raise RuntimeError('lost execution')
        bundle.execution_health = Lost()
        with pytest.raises(RuntimeError, match='lost execution'):
            app.issue_route_execution(bundle)
        with pytest.raises(ResourceBusy), bundle.borrow():
            pass


def test_issue_rejects_changed_frozen_snapshot(capacity):
    from dataclasses import replace
    with closing(reserve(capacity)) as bundle:
        bundle.snapshot = replace(bundle.snapshot, operation_id='different')
        with pytest.raises(app.CollectionRouteError):
            app.issue_route_execution(bundle)


def test_issue_commit_unknown_cleanup_keeps_business_blocked(capacity, monkeypatch):
    with closing(reserve(capacity)) as bundle:
        issue = bundle.route_operation_store.issue
        def unknown(operation):
            issue(operation)
            raise RuntimeError('commit result lost')
        monkeypatch.setattr(bundle.route_operation_store, 'issue', unknown)
        with pytest.raises(RuntimeError, match='commit result lost'):
            app.issue_route_execution(bundle)
        with pytest.raises(ResourceBusy), bundle.borrow():
            pass
    with sqlite3.connect(bundle.snapshot.scheduler_db_path) as db:
        assert db.execute('SELECT state FROM route_operations').fetchone() == ('ended',)


def test_required_probe_runs_under_reservation_without_granting_business(capacity, monkeypatch):
    calls = []
    def probe(bundle):
        calls.append(bundle.account_id)
        with pytest.raises(ResourceBusy), bundle.borrow():
            pass
        return app.route_contract().ProbeReceipt(bundle.snapshot.proxy_id,
            bundle.snapshot.config_revision, 'probe', '203.0.113.9', time.time())
    monkeypatch.setattr(app, '_run_maintenance_probe', probe)
    with closing(reserve(capacity)) as bundle:
        assert calls == [bundle.account_id]
        assert bundle.route_issue_pending


def test_issue_rechecks_binding_after_prepare(capacity):
    accounts, entries = capacity
    with closing(reserve(capacity)) as bundle:
        with accounts._connect() as db:
            db.execute('UPDATE crawler_accounts SET binding_revision=binding_revision+1 WHERE id=?',
                       (entries[0]['id'],))
        with pytest.raises(app.CollectionRouteError):
            app.issue_route_execution(bundle)
        with sqlite3.connect(bundle.snapshot.scheduler_db_path) as db:
            assert db.execute('SELECT count(*) FROM route_operations').fetchone() == (0,)


def test_issue_does_not_refill_an_existing_ticket(capacity):
    with closing(reserve(capacity)) as bundle:
        app.issue_route_execution(bundle)
        with pytest.raises(app.CollectionRouteError):
            app.issue_route_execution(bundle)


def test_real_runner_prepares_frozen_reservation_before_issue(pool_setup, tmp_path, monkeypatch):
    from contextlib import contextmanager
    from backend.audit_agent.collection_recovery_runner import CollectionRecoveryRunner
    from tests.test_collection_recovery_runner import producer, SUCCESS
    s = pool_setup
    s.calls = []
    s.health.deadline = time.monotonic() + 300
    monkeypatch.setattr(app.settings, 'crawler_safety_enabled', True)
    monkeypatch.setattr(app, '_run_maintenance_probe', lambda bundle: app.route_contract().ProbeReceipt(
        bundle.snapshot.proxy_id, bundle.snapshot.config_revision, 'probe', '203.0.113.9', time.time()))
    bundles = []
    @contextmanager
    def route(account):
        with closing(app.reserve_route_execution(account, 'job', s.owners[0], account_store=s.accounts)) as bundle:
            bundles.append(bundle)
            bundle.execution_health = s.health
            yield bundle
    prepare = s.recovery.prepare
    def checked_prepare(*args, **kwargs):
        bundle = bundles[-1]
        assert bundle.route_issue_pending
        assert kwargs['route_id'] == bundle.snapshot.operation_id
        with sqlite3.connect(bundle.snapshot.scheduler_db_path) as db:
            assert db.execute('SELECT count(*) FROM route_operations').fetchone() == (0,)
        return prepare(*args, **kwargs)
    monkeypatch.setattr(s.recovery, 'prepare', checked_prepare)
    runner = CollectionRecoveryRunner(s.pool, s.recovery, s.health, tmp_path / 'reads', route,
        s.health.checkpoint, clock_ms=lambda: s.clock[0], sleep=s.pool.sleep)
    read = producer(s, [SUCCESS])
    def checked_read(claimed, bundle, directory):
        assert not bundle.route_issue_pending
        with sqlite3.connect(bundle.snapshot.scheduler_db_path) as db:
            assert db.execute('SELECT state FROM route_operations').fetchone() == ('issued',)
        return read(claimed, bundle, directory)
    assert runner.read('term', 'search', {}, checked_read).contents == [{'id': 'one'}]
    assert len(s.calls) == 1 and not bundles[0].pass_fds


def test_issue_rejects_expired_exit_observation(capacity, monkeypatch):
    with closing(reserve(capacity)) as bundle:
        now = time.time() + app.settings.crawler_exit_observation_ttl + 1
        monkeypatch.setattr(app.time, 'time', lambda: now)
        with pytest.raises(app.CollectionRouteError):
            app.issue_route_execution(bundle)
        with sqlite3.connect(bundle.snapshot.scheduler_db_path) as db:
            assert db.execute('SELECT count(*) FROM route_operations').fetchone() == (0,)
