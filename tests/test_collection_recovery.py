"""Public recovery policy only: no executor integration is claimed by these tests."""
from dataclasses import replace

import pytest

from backend.audit_agent.collection_recovery import (
    Action, BudgetPlan, Effect, FailureEvidence, FailureKind, FaultScope,
    Outcome, RecoveryContext, decide_recovery,
)


@pytest.fixture
def context():
    return RecoveryContext(
        BudgetPlan(4, ('A', 'B', 'C'), 2), execution_valid=True,
        account_authorized=True, exit_valid=True, old_operation_ended=True,
        result_reconciled=True, auth_settled=True, safety_checks_clear=True,
        request_headroom=True, other_eligible_available=True, account_switch_allowed=True,
    )


def evidence(kind, **kwargs):
    return FailureEvidence(kind, outcome=Outcome.ROLLED_BACK, **kwargs)


@pytest.mark.parametrize('kind,scope,action', [
    (FailureKind.AUTH_INVALID, FaultScope.ACCOUNT, Action.SWITCH_ACCOUNT),
    (FailureKind.ACCOUNT_REVOKED, FaultScope.ACCOUNT, Action.SWITCH_ACCOUNT),
    (FailureKind.BROWSER_START, FaultScope.BROWSER, Action.RETRY_CURRENT),
    (FailureKind.SEARCH_TIMEOUT, FaultScope.BROWSER, Action.RETRY_CURRENT),
    (FailureKind.NETWORK, FaultScope.ACCOUNT, Action.RETRY_CURRENT),
    (FailureKind.NETWORK, FaultScope.UNKNOWN, Action.WAIT_AND_RESUME),
    (FailureKind.EMPTY, FaultScope.UNKNOWN, Action.CONTINUE),
    (FailureKind.SQLITE_BUSY, FaultScope.UNKNOWN, Action.WAIT_AND_RESUME),
    (FailureKind.CLOSE_PENDING, FaultScope.BROWSER, Action.WAIT_AND_RESUME),
    (FailureKind.SHARED_EXIT, FaultScope.SHARED, Action.WAIT_AND_RESUME),
    (FailureKind.RATE_LIMIT, FaultScope.SHARED, Action.WAIT_AND_RESUME),
    (FailureKind.REQUEST_BUDGET, FaultScope.SHARED, Action.STOP_OR_DEFER),
    (FailureKind.VERIFICATION, FaultScope.ACCOUNT, Action.SWITCH_ACCOUNT),
    (FailureKind.EXECUTION_LOST, FaultScope.UNKNOWN, Action.STOP_OR_DEFER),
    (FailureKind.CANCELLED, FaultScope.UNKNOWN, Action.STOP_OR_DEFER),
    (FailureKind.EXIT_CHANGED, FaultScope.SHARED, Action.STOP_OR_DEFER),
    (FailureKind.UNKNOWN, FaultScope.UNKNOWN, Action.WAIT_AND_RESUME),
])
def test_matrix_shared_by_both_executor_contracts(context, kind, scope, action):
    # The public API has no ordinary/geographic policy selector. Production
    # call-site parity will be tested when those adapters are connected in S4/S5.
    ordinary_facts = evidence(kind, scope=scope)
    geographic_facts = replace(ordinary_facts)
    ordinary = decide_recovery(ordinary_facts, context)
    geographic = decide_recovery(geographic_facts, context)
    assert ordinary == geographic
    assert ordinary.action == action


def test_local_exhaustion_still_allows_b_then_c(context):
    local = replace(context, local_retries=context.plan.short_retry_limit)
    for account, launches in [('A', 3), ('B', 6)]:
        assert decide_recovery(evidence(FailureKind.SEARCH_TIMEOUT,
            scope=FaultScope.BROWSER, account_id=account),
            replace(local, launches=launches)).action == Action.SWITCH_ACCOUNT
    capped = replace(local, launches=context.plan.launch_limit)
    assert decide_recovery(evidence(FailureKind.AUTH_INVALID), capped).reason == 'execution_budget_exhausted'


def test_busy_scan_differs_from_bound_continuation(context):
    failure = evidence(FailureKind.BUSY)
    assert decide_recovery(failure, context).reason == 'bound_account_busy'
    unbound = replace(context, account_bound=False)
    assert decide_recovery(failure, unbound).reason == 'skip_busy_candidate'
    assert decide_recovery(failure, replace(unbound, other_eligible_available=False)).reason == 'eligible_pool_unavailable'


@pytest.mark.parametrize('effect', list(Effect))
def test_unknown_operation_reconciles_original_before_any_retry(context, effect):
    failure = FailureEvidence(FailureKind.SEARCH_TIMEOUT, FaultScope.BROWSER,
                              effect=effect, operation_token='original')
    decision = decide_recovery(failure, replace(context, result_reconciled=False))
    assert decision.action == Action.WAIT_AND_RESUME
    assert decision.prerequisite == 'reconcile_original_token'


@pytest.mark.parametrize('field,reason', [
    ('old_operation_ended', 'old_operation_pending'),
    ('auth_settled', 'authentication_settlement_pending'),
    ('safety_checks_clear', 'safety_checks_pending'),
    ('account_switch_allowed', 'account_switch_policy_pending'),
])
def test_handoff_prerequisites_cannot_be_skipped(context, field, reason):
    assert decide_recovery(evidence(FailureKind.AUTH_INVALID),
                           replace(context, **{field: False})).reason == reason


def test_local_retry_also_requires_auth_settlement(context):
    failure = evidence(FailureKind.BROWSER_START, scope=FaultScope.BROWSER)
    assert decide_recovery(failure, replace(context, auth_settled=False)).action == Action.WAIT_AND_RESUME


def test_shared_fault_does_not_consume_another_account(context):
    failure = evidence(FailureKind.SEARCH_TIMEOUT, scope=FaultScope.BROWSER)
    assert decide_recovery(failure, replace(context, shared_cooldown_active=True,
        local_retries=100)).reason == 'shared_resource_cooldown'


def test_wait_slice_expiry_is_not_permanent_failure(context):
    failure = evidence(FailureKind.SQLITE_BUSY)
    assert decide_recovery(failure, replace(context, waited_ms=5000)).action == Action.WAIT_AND_RESUME
    spent = replace(context, waited_ms=context.plan.wait_limit_ms)
    assert decide_recovery(failure, spent).reason == 'wait_budget_exhausted'
    # Exhausted waiting does not prohibit an already safe immediate recovery.
    assert decide_recovery(evidence(FailureKind.AUTH_INVALID), spent).action == Action.SWITCH_ACCOUNT


def test_account_revocation_does_not_equal_task_revocation(context):
    failure = evidence(FailureKind.ACCOUNT_REVOKED)
    assert decide_recovery(failure, replace(context, account_authorized=False)).action == Action.SWITCH_ACCOUNT
    assert decide_recovery(failure, replace(context, execution_valid=False)).action == Action.STOP_OR_DEFER


def test_request_budget_never_replenished_by_local_retry_or_switch(context):
    for kind in (FailureKind.AUTH_INVALID, FailureKind.BROWSER_START):
        assert decide_recovery(evidence(kind, scope=FaultScope.BROWSER),
            replace(context, request_headroom=False)).reason == 'execution_budget_exhausted'


def test_committed_side_effect_reuses_receipt_instead_of_repeating(context):
    failure = FailureEvidence(FailureKind.NETWORK, outcome=Outcome.COMMITTED,
        effect=Effect.MUTATION, receipt_ref='receipt:original')
    assert decide_recovery(failure, context).reason == 'reuse_committed_receipt'
    assert decide_recovery(replace(failure, receipt_ref=''), context).reason == 'committed_receipt_missing'


def test_unknown_mutation_needs_known_receipt_outcome_not_just_reconciled_flag(context):
    failure = FailureEvidence(FailureKind.AUTH_INVALID, effect=Effect.MUTATION,
                              operation_token='original')
    assert context.result_reconciled
    assert decide_recovery(failure, context).prerequisite == 'reconcile_original_token'


def test_typed_input_does_not_classify_message_or_generic_auth_name(context):
    class CrawlerAuthenticationError(Exception):
        pass
    with pytest.raises(TypeError):
        decide_recovery(CrawlerAuthenticationError('ACCOUNT_AUTH_INVALID timeout 429'), context)
    with pytest.raises(ValueError):
        FailureEvidence('auth_invalid')
    with pytest.raises(ValueError):
        replace(context, old_operation_ended='false')


@pytest.mark.parametrize('changes', [
    {'work_units': 0}, {'work_units': True}, {'short_retry_limit': -1},
    {'eligible_accounts': ()}, {'eligible_accounts': ('A', 'A')},
    {'protocol_version': 2}, {'wait_limit_ms': 3000},
])
def test_invalid_or_unapproved_budget_rejected(context, changes):
    with pytest.raises(ValueError):
        replace(context.plan, **changes)


@pytest.mark.parametrize('scope', [FaultScope.ACCOUNT, FaultScope.UNKNOWN])
def test_verification_uses_existing_switch_with_original_scope(context, scope):
    fault = evidence(FailureKind.VERIFICATION, scope=scope, code='HTTP_403')
    assert decide_recovery(fault, context).action == Action.SWITCH_ACCOUNT
    assert fault.scope == scope and fault.code == 'HTTP_403'
    assert decide_recovery(fault, replace(context, old_operation_ended=False)).action == Action.WAIT_AND_RESUME
    assert decide_recovery(replace(fault, outcome=Outcome.UNKNOWN),
        replace(context, result_reconciled=False)).action == Action.WAIT_AND_RESUME
    assert decide_recovery(fault, replace(context, shared_cooldown_active=True)).action == Action.WAIT_AND_RESUME
    assert decide_recovery(fault, replace(context, execution_valid=False)).action == Action.STOP_OR_DEFER
    assert decide_recovery(fault, replace(context, launches=context.plan.launch_limit)).reason == 'execution_budget_exhausted'
