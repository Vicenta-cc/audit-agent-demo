"""Offline search READ_TIMEOUT regressions; real temporary pool and ledger."""
from dataclasses import replace

import pytest

from tests.test_on_demand_accounts import pool_setup
from tests.test_collection_recovery_runner import setup, producer, SUCCESS
from tests.test_collection_recovery_phase_policy import context, failure
from backend.audit_agent.collection_recovery import (
    Action, BudgetPlan, Decision, Effect, FailureKind, Outcome, decide_recovery,
)
from backend.audit_agent.collection_recovery_runner import CollectionRecoveryRunner, RecoveryDeferred
from backend.audit_agent.crawler_read_operation import current_read_operation


TIMEOUT = ('search_timeout', 'unknown', 'search', 'READ_TIMEOUT')


def rebuild(s):
    s.runner = CollectionRecoveryRunner(
        s.pool, s.recovery, s.health, s.runner.root, s.route,
        s.health.checkpoint, clock_ms=lambda: s.clock[0], sleep=s.pool.sleep)


def test_search_read_timeout_retries_frozen_budget_then_b_and_c(setup):
    s = setup
    r = s.recovery.snapshot()['plan']['short_retry_limit']
    read = producer(s, [TIMEOUT] * (2 * (r + 1)) + [SUCCESS])
    result = s.runner.read('keyword', 'search', {'keyword': 'sample'}, read)
    assert result.contents == [{'id': 'one'}]
    assert s.calls == [s.ids[0]] * (r + 1) + [s.calls[r + 1]] * (r + 1) + [s.calls[-1]]
    assert len(set(s.calls)) == 3
    state = s.recovery.snapshot()
    assert state['launches'] == 2 * (r + 1) + 1
    assert state['local_retries'] == 2 * r
    assert state['auth_failures'] == 0 and not state['shared_cooldowns']
    assert all(a['status'] == 'settled' for a in state['attempts'].values())
    assert len(s.closed) == len(s.calls)
    assert s.runner.read('keyword', 'search', {'keyword': 'sample'}, read).contents == result.contents
    assert len(s.calls) == state['launches']


def test_search_retry_charge_survives_runner_rebuild(setup, monkeypatch):
    s = setup
    r = s.recovery.snapshot()['plan']['short_retry_limit']
    assert r > 0  # Reuse the pool's frozen plan; never replace it in a test.
    original = s.recovery.record_disposition

    def crash_after_charge(*args, **kwargs):
        result = original(*args, **kwargs)
        if kwargs['action'] == Action.RETRY_CURRENT:
            raise RuntimeError('offline crash after durable retry charge')
        return result

    monkeypatch.setattr(s.recovery, 'record_disposition', crash_after_charge)
    read = producer(s, [TIMEOUT] * (r + 1) + [SUCCESS])
    with pytest.raises(RuntimeError, match='offline crash after durable retry charge'):
        s.runner.read('keyword', 'search', {}, read)
    before = s.recovery.snapshot()
    assert before['launches'] == 1 and before['local_retries'] == 1
    monkeypatch.setattr(s.recovery, 'record_disposition', original)
    rebuild(s)
    assert s.runner.read('keyword', 'search', {}, read).contents
    state = s.recovery.snapshot()
    assert s.calls[:r + 1] == [s.ids[0]] * (r + 1)
    assert s.calls[-1] != s.ids[0]
    assert state['launches'] == r + 2 and state['local_retries'] == r
    assert state['launch_limit'] == before['launch_limit']


def test_historical_scope_wait_resumes_only_settled_search_timeout(setup, monkeypatch):
    s = setup
    monkeypatch.setattr(s.runner, '_decision', lambda *args: Decision(
        Action.WAIT_AND_RESUME, 'fault_scope_unconfirmed', 'classify_local_or_shared_failure'))
    read = producer(s, [TIMEOUT, SUCCESS])
    with pytest.raises(RecoveryDeferred) as stopped:
        s.runner.read('keyword', 'search', {}, read)
    assert stopped.value.reason == 'fault_scope_unconfirmed'
    before = s.recovery.snapshot()
    attempt_id, attempt = next(iter(before['attempts'].items()))
    assert attempt['status'] == 'settled'
    assert attempt['disposition']['reason'] == 'fault_scope_unconfirmed'
    assert before['launches'] == 1 and before['local_retries'] == 0
    rebuild(s)  # Restores the actual class method, leaving historical evidence intact.
    assert s.runner.read('keyword', 'search', {}, read).contents
    assert s.calls == [s.ids[0], s.ids[0]]
    state = s.recovery.snapshot()
    assert state['launches'] == 2 and state['local_retries'] == 1
    assert state['wait_used_ms'] >= before['wait_used_ms']
    resumed = state['attempts'][attempt_id]
    assert resumed.get('disposition_resolution')
    assert 'disposition_resolution' not in attempt
    assert {key: resumed[key] for key in attempt} == attempt
    assert resumed['disposition'] == attempt['disposition']
    assert resumed['read_result'] == attempt['read_result']
    assert resumed['account_id'] == attempt['account_id']
    assert resumed['auth_generation'] == attempt['auth_generation']


@pytest.mark.parametrize('changes', [
    {'kind': FailureKind.NETWORK}, {'code': 'OTHER'}, {'phase': 'detail'},
    {'phase': 'homepage'},
])
def test_unknown_network_or_other_phase_does_not_gain_search_timeout_permission(changes):
    evidence = failure(phase='search', code='READ_TIMEOUT')
    decision = decide_recovery(replace(evidence, **changes), context())
    assert decision.action == Action.WAIT_AND_RESUME
    assert decision.reason == 'fault_scope_unconfirmed'


@pytest.mark.parametrize('changes', [
    {'old_operation_ended': False}, {'safety_checks_clear': False},
    {'auth_settled': False}, {'shared_cooldown_active': True},
    {'execution_valid': False}, {'exit_valid': False}, {'request_headroom': False},
])
def test_search_timeout_never_overrides_safety_guards(changes):
    decision = decide_recovery(failure(phase='search', code='READ_TIMEOUT'), context(**changes))
    assert decision.action in {Action.WAIT_AND_RESUME, Action.STOP_OR_DEFER}


@pytest.mark.parametrize('effect', [Effect.READ, Effect.MUTATION])
def test_unknown_result_is_not_a_settled_search_timeout(effect):
    decision = decide_recovery(
        failure(phase='search', code='READ_TIMEOUT', outcome=Outcome.UNKNOWN, effect=effect),
        context(result_reconciled=False))
    assert decision.action == Action.WAIT_AND_RESUME
    assert decision.reason == 'outcome_unknown'


def test_missing_receipt_remains_pending_after_rebuild(setup):
    s = setup

    def read(claimed, route, directory):
        s.calls.append(claimed.account['id'])
        operation = current_read_operation()
        operation.environment(claimed.account['id'])
        operation.capture_after_drain()
        operation._adapter_returned = True
        raise RuntimeError('read timed out but no typed receipt exists')

    for _ in range(2):
        with pytest.raises(RecoveryDeferred):
            s.runner.read('keyword', 'search', {}, read)
        rebuild(s)
    state = s.recovery.snapshot()
    assert len(s.calls) == state['launches'] == 1
    assert state['local_retries'] == 0
    assert next(iter(state['attempts'].values()))['status'] == 'pending'


def test_empty_output_then_search_timeout_shares_frozen_retry_budget(setup):
    s = setup
    r = s.recovery.snapshot()['plan']['short_retry_limit']
    assert r > 0
    read = producer(s, [('empty_output', 'unknown', 'search', 'COLLECTION_EMPTY_OUTPUT')]
                    + [TIMEOUT] * r + [SUCCESS])
    assert s.runner.read('keyword', 'search', {}, read).contents
    assert s.calls[:r + 1] == [s.ids[0]] * (r + 1)
    assert len(s.calls) == r + 2 and s.calls[-1] != s.ids[0]
    state = s.recovery.snapshot()
    assert state['local_retries'] == r and state['launches'] == r + 2
    assert state['auth_failures'] == 0


@pytest.mark.parametrize('fault', [
    ('search_timeout', 'shared', 'search', 'READ_TIMEOUT'),
    ('rate_limit', 'shared', 'search', 'HTTP_429'),
])
def test_explicit_shared_timeout_and_rate_limit_never_rotate(setup, fault):
    s = setup
    read = producer(s, [fault, SUCCESS])
    for _ in range(2):
        with pytest.raises(RecoveryDeferred) as stopped:
            s.runner.read('keyword', 'search', {}, read)
        assert stopped.value.reason in {'shared_resource_cooldown', 'shared_recovery_probe_required', 'reconcile_active_wait'}
        rebuild(s)
    assert s.calls == [s.ids[0]]
    assert s.recovery.snapshot()['launches'] == 1
    assert s.recovery.snapshot()['local_retries'] == 0


def test_search_timeout_respects_frozen_launch_budget():
    c = context()
    decision = decide_recovery(failure(phase='search', code='READ_TIMEOUT'),
                               replace(c, launches=c.plan.launch_limit))
    assert decision.action == Action.STOP_OR_DEFER
    assert decision.reason == 'execution_budget_exhausted'


def test_zero_frozen_retries_switches_without_retry_and_stops_at_launch_cap():
    plan = BudgetPlan(1, ('A', 'B', 'C'), 0)
    c = context(plan=plan)
    evidence = failure(phase='search', code='READ_TIMEOUT')
    assert decide_recovery(evidence, c).action == Action.SWITCH_ACCOUNT
    decision = decide_recovery(evidence, replace(c, launches=plan.launch_limit))
    assert decision.action == Action.STOP_OR_DEFER
    assert decision.reason == 'execution_budget_exhausted'


@pytest.mark.parametrize('effect,outcome,reconciled', [
    (Effect.READ, Outcome.UNKNOWN, True),
    (Effect.MUTATION, Outcome.UNKNOWN, True),
    (Effect.MUTATION, Outcome.ROLLED_BACK, True),
    (Effect.MUTATION, Outcome.NOT_STARTED, True),
    (Effect.MUTATION, Outcome.COMMITTED, True),
])
def test_search_timeout_does_not_authorize_unknown_or_mutating_operations(effect, outcome, reconciled):
    decision = decide_recovery(
        failure(phase='search', code='READ_TIMEOUT', effect=effect, outcome=outcome),
        context(result_reconciled=reconciled))
    assert decision.action == Action.WAIT_AND_RESUME
    assert decision.action not in {Action.RETRY_CURRENT, Action.SWITCH_ACCOUNT}
