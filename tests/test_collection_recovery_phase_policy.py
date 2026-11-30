"""Frozen aggregate budget and narrow UNKNOWN homepage diagnosis."""
from dataclasses import replace
import pytest
from backend.audit_agent.collection_recovery import (
    Action, BudgetPlan, Effect, FailureEvidence, FailureKind, FaultScope, Outcome,
    RecoveryContext, decide_recovery,
)


def context(**changes):
    c = RecoveryContext(BudgetPlan(2, ('A', 'B', 'C'), 2), execution_valid=True,
        account_authorized=True, exit_valid=True, old_operation_ended=True,
        result_reconciled=True, auth_settled=True, safety_checks_clear=True,
        request_headroom=True, other_eligible_available=True, account_switch_allowed=True,
        diagnostic_timeout_allowed=True, diagnostic_accounts_used=1)
    return replace(c, **changes)


def failure(**changes):
    f = FailureEvidence(FailureKind.SEARCH_TIMEOUT, scope=FaultScope.UNKNOWN,
        outcome=Outcome.COMMITTED, effect=Effect.READ, phase='homepage', code='PAGE_INITIALIZATION_TIMEOUT')
    return replace(f, **changes)


def test_phase_limit_changes_current_retry_only():
    f = failure(scope=FaultScope.BROWSER)
    assert decide_recovery(f, context()).action == Action.RETRY_CURRENT
    assert decide_recovery(f, context(local_retry_limit=0)).action == Action.SWITCH_ACCOUNT
    assert context(local_retry_limit=0).plan.launch_limit == 18


@pytest.mark.parametrize('value', [-1, 3, True, 0.1])
def test_phase_retry_limit_validated(value):
    with pytest.raises(ValueError):
        context(local_retry_limit=value)


def test_unknown_timeout_diagnosis_bounded_to_two_accounts():
    assert decide_recovery(failure(), context()).action == Action.RETRY_CURRENT
    decision = decide_recovery(failure(), context(local_retry_limit=0))
    assert decision.action == Action.SWITCH_ACCOUNT and 'unknown_scope' in decision.reason
    decision = decide_recovery(failure(), context(local_retry_limit=0, diagnostic_accounts_used=2))
    assert decision.action == Action.WAIT_AND_RESUME and decision.prerequisite == 'shared_recovery_probe'


@pytest.mark.parametrize('changes', [dict(code='OTHER'), dict(phase='search'), dict(kind=FailureKind.NETWORK)])
def test_no_other_unknown_scope_gets_diagnostic_permission(changes):
    assert decide_recovery(failure(**changes), context(local_retry_limit=0)).action == Action.WAIT_AND_RESUME


@pytest.mark.parametrize('changes', [dict(shared_cooldown_active=True), dict(old_operation_ended=False),
    dict(result_reconciled=False), dict(safety_checks_clear=False), dict(auth_settled=False),
    dict(account_switch_allowed=False), dict(other_eligible_available=False)])
def test_diagnostic_preserves_safety_precedence(changes):
    f = failure(outcome=Outcome.UNKNOWN) if 'result_reconciled' in changes else failure()
    assert decide_recovery(f, context(local_retry_limit=0, **changes)).action == Action.WAIT_AND_RESUME


@pytest.mark.parametrize('kind', [FailureKind.VERIFICATION, FailureKind.EXIT_CHANGED, FailureKind.EXECUTION_LOST])
def test_diagnosis_does_not_bypass_hard_stop(kind):
    assert decide_recovery(failure(kind=kind), context()).action == Action.STOP_OR_DEFER


def test_checked_diagnostic_opt_in_and_budget_required():
    assert decide_recovery(failure(), context(diagnostic_timeout_allowed=False)).reason == 'fault_scope_unconfirmed'
    with pytest.raises(ValueError):
        context(diagnostic_timeout_allowed=1)
    with pytest.raises(ValueError):
        context(diagnostic_accounts_used=-1)
    assert decide_recovery(failure(), context(launches=18)).reason == 'execution_budget_exhausted'
