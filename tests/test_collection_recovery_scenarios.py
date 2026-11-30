"""Compose the public policy and ledger; platform executors are not connected yet."""
from dataclasses import replace
import sqlite3

import pytest

from backend.audit_agent.collection_recovery import (
    Action, BudgetPlan, Effect, FailureEvidence, FailureKind, FaultScope,
    Outcome, RecoveryContext, decide_recovery,
)
from backend.audit_agent.collection_recovery_store import CollectionRecoveryStore, RecoveryBlocked


@pytest.mark.parametrize('phase', ['search_first', 'search_page', 'detail'])
def test_a_auth_b_local_failure_c_success_after_takeover_without_budget_refill(tmp_path, phase):
    path = tmp_path / 'run.sqlite3'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE investigation_runs(id TEXT PRIMARY KEY, claim_token TEXT, status TEXT)')
        db.execute("INSERT INTO investigation_runs VALUES('run','claim-1','RUNNING')")
    CollectionRecoveryStore.install(path)
    ledger = CollectionRecoveryStore(path, 'run', 'claim-1', local_health_check=lambda: None)
    plan = BudgetPlan(1, ('A', 'B', 'C'), 1)
    ledger.freeze('freeze', plan)
    base = RecoveryContext(plan, execution_valid=True, account_authorized=True,
        exit_valid=True, old_operation_ended=True, result_reconciled=True,
        auth_settled=True, safety_checks_clear=True, request_headroom=True,
        other_eligible_available=True, account_switch_allowed=True)

    def start(token, account):
        return ledger.prepare(token, account_id=account, auth_generation='g1',
            route_id='route-' + token, incident_id='current-keyword', phase=phase,
            effect=Effect.READ, now_ms=100)

    def finish(token, attempt):
        ledger.settle(token, attempt, outcome=Outcome.COMMITTED,
            evidence_ref='known-response-' + attempt, old_operation_ended=True, reconciled=True)

    assert start('a', 'A')['launch_allowed']
    # No decision or newly created token can bypass an unresolved old operation.
    with pytest.raises(RecoveryBlocked):
        start('unsafe-b', 'B')
    finish('finish-a', 'a')
    ledger.auth_failure('a-auth', account_id='A', auth_generation='g1', cooldown_until_ms=1000)
    failure = FailureEvidence(FailureKind.AUTH_INVALID, FaultScope.ACCOUNT,
        Outcome.COMMITTED, phase=phase, account_id='A', operation_token='a')
    assert decide_recovery(failure, replace(base,
        launches=ledger.snapshot()['launches'])).action == Action.SWITCH_ACCOUNT

    assert start('b', 'B')['launch_allowed']
    finish('finish-b', 'b')
    failure = FailureEvidence(FailureKind.SEARCH_TIMEOUT, FaultScope.BROWSER,
        Outcome.ROLLED_BACK, phase=phase, account_id='B', operation_token='b')
    assert decide_recovery(failure, replace(base, launches=2)).action == Action.RETRY_CURRENT
    ledger.record_local_retry('b-local', incident_id='current-keyword', account_id='B')
    assert start('b-retry', 'B')['launch_allowed']
    finish('finish-b-retry', 'b-retry')

    # Takeover observes the same aggregate ledger, with no login/session reset.
    with sqlite3.connect(path) as db:
        db.execute("UPDATE investigation_runs SET claim_token='claim-2'")
    ledger = CollectionRecoveryStore(path, 'run', 'claim-2', local_health_check=lambda: None)
    persisted = ledger.snapshot()
    assert (persisted['launches'], persisted['local_retries'], persisted['auth_failures']) == (3, 1, 1)
    local_count = next(iter(persisted['incidents'].values()))
    assert decide_recovery(failure, replace(base, launches=persisted['launches'],
        local_retries=local_count)).action == Action.SWITCH_ACCOUNT
    assert start('c', 'C')['launch_allowed']
    finish('finish-c', 'c')
    ledger.progress('progress-c', progress_id='content-receipt-c', incident_id='current-keyword',
                    evidence_ref='durable-result-c')
    after = ledger.snapshot()
    assert after['launches'] == 4 and after['local_retries'] == 1 and after['auth_failures'] == 1
    assert after['attempts']['a']['creating_claim'] == 'claim-1'
    assert after['attempts']['c']['creating_claim'] == 'claim-2'
    assert set(after['attempts']) == {'a', 'b', 'b-retry', 'c'}
    assert after['launch_limit'] == 6
