"""Original account guard remains authoritative for pre-READ database aborts."""
from contextlib import contextmanager
import pytest
from tests.test_on_demand_accounts import pool_setup
from tests.test_collection_recovery_runner import setup, producer, SUCCESS
from backend.audit_agent.collection_recovery_runner import RecoveryDeferred


def states(s):
    with s.accounts._connect() as db:
        return [r[0] for r in db.execute('SELECT state FROM crawler_account_operations')]


def fail_inside_route(s, monkeypatch, reason='database_read_budget_unavailable'):
    original = s.runner._reconcile_busy_intents
    calls = []
    def fail():
        calls.append(True)
        if len(calls) == 2:
            raise RecoveryDeferred(reason)
        return original()
    monkeypatch.setattr(s.runner, '_reconcile_busy_intents', fail)


def test_preprepare_database_defer_settles_account_only_after_route_exit(setup, monkeypatch):
    s = setup
    fail_inside_route(s, monkeypatch)
    original_route = s.route
    @contextmanager
    def route(account):
        with original_route(account) as value:
            yield value
            assert states(s) == ['pending']
    s.runner.route_factory = route
    with pytest.raises(RecoveryDeferred) as caught:
        s.runner.read('work', 'search', {}, lambda *a: pytest.fail('READ not started'))
    assert caught.value.reason == 'database_read_budget_unavailable'
    assert states(s) == ['non_auth_error']
    assert len(s.closed) == 1
    assert s.recovery.snapshot()['attempts'] == {}
    assert s.recovery.snapshot()['active_wait'] is None


def test_prepare_invoked_unknown_retains_pending(setup, monkeypatch):
    s = setup
    def unknown(*args, **kwargs):
        raise RecoveryDeferred('database_read_budget_unavailable')
    monkeypatch.setattr(s.recovery, 'prepare', unknown)
    with pytest.raises(RecoveryDeferred) as caught:
        s.runner.read('work', 'search', {}, lambda *a: pytest.fail('READ not started'))
    assert caught.value.reason == 'original_operation_pending'
    assert states(s) == ['pending']


def test_preprepare_route_close_failure_retains_pending(setup, monkeypatch):
    s = setup
    fail_inside_route(s, monkeypatch)
    @contextmanager
    def route(account):
        with s.route(account) as value:
            yield value
            raise RecoveryDeferred('database_read_budget_unavailable')
    s.runner.route_factory = route
    with pytest.raises(RecoveryDeferred) as caught:
        s.runner.read('work', 'search', {}, lambda *a: pytest.fail('READ not started'))
    assert caught.value.reason == 'original_operation_pending'
    assert states(s) == ['pending']


def test_non_database_preprepare_unknown_is_not_settled(setup, monkeypatch):
    s = setup
    fail_inside_route(s, monkeypatch, 'unknown_intent_unconfirmed')
    with pytest.raises(RecoveryDeferred):
        s.runner.read('work', 'search', {}, lambda *a: pytest.fail('READ not started'))
    assert states(s) == ['pending']


def test_preprepare_confirmation_cannot_override_actual_guard_drain_refusal(setup, monkeypatch):
    from backend.audit_agent import account_operation_guard
    s = setup
    fail_inside_route(s, monkeypatch)
    monkeypatch.setattr(account_operation_guard, 'account_operation_drain_check', lambda: lambda: False)
    with pytest.raises(RecoveryDeferred) as caught:
        s.runner.read('work', 'search', {}, lambda *a: pytest.fail('READ not started'))
    assert caught.value.reason == 'original_operation_pending'
    assert states(s) == ['pending']
