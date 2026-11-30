"""Offline protocol-selection and public disclosure contracts."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from backend.audit_agent.collection_recovery_setup import select_wait_policy
from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
from backend.audit_agent.collection_recovery_reporting import (
    summarize_recovery, validate_recovery_summary, recovery_completeness,
)
from tests.test_collection_recovery_reporting import ledger
from tests.test_ordinary_collection_recovery import setup
from tests.test_on_demand_accounts import pool_setup


def selector(intents=()):
    choices = []
    return SimpleNamespace(busy_intents=SimpleNamespace(read_all=lambda: list(intents)),
                           activate_wait_policy=choices.append), choices


@pytest.mark.parametrize('state,contract,expected', [
    (None, None, 'claim_local_v1'),
    ({}, None, None),
    (None, {}, None),
    ({'wait_policy': 'claim_local_v1'}, {'wait_policy': 'claim_local_v1'}, 'claim_local_v1'),
])
def test_policy_follows_frozen_evidence(state, contract, expected):
    runner, choices = selector()
    before = deepcopy((state, contract))
    assert select_wait_policy(runner, state, contract) == expected
    assert choices == [expected]
    assert (state, contract) == before


def test_old_busy_evidence_never_silently_migrates():
    runner, choices = selector([{'old': 'evidence'}])
    assert select_wait_policy(runner, None) is None
    with pytest.raises(RecoveryDeferred, match='SUPPLEMENT_DEFERRED'):
        select_wait_policy(runner, {'wait_policy': 'claim_local_v1'})
    assert choices == [None]


@pytest.mark.parametrize('state,contract', [
    ({}, {'wait_policy': 'claim_local_v1'}),
    ({'wait_policy': 'claim_local_v1'}, {}),
    ({'wait_policy': 'future'}, None),
])
def test_mismatch_and_unknown_policy_fail_closed(state, contract):
    runner, choices = selector()
    with pytest.raises(RecoveryDeferred):
        select_wait_policy(runner, state, contract)
    assert choices == []


def test_factory_uses_one_claim_controller_across_rebuild(setup):
    first, _, contract = setup.call()
    second, _, resumed = setup.call()
    assert first.local_wait is second.local_wait
    assert first.pool.wait_event.__self__ is first
    assert second.pool.wait_event.__self__ is second
    assert contract == resumed
    assert contract['wait_policy'] == 'claim_local_v1'
    assert second.recovery.snapshot()['wait_policy'] == 'claim_local_v1'


def test_local_report_discloses_unavailable_cross_claim_seconds():
    state = ledger()
    state['wait_policy'] = 'claim_local_v1'
    summary = summarize_recovery(state)
    assert summary['version'] == 2
    assert summary['wait_used_ms'] == 1200
    assert summary['wait_accounting']['wait_used_ms_scope'] == 'legacy_ledger_only'
    assert summary['wait_accounting']['cross_claim_elapsed_available'] is False
    assert validate_recovery_summary(summary) == summary
    paragraphs = ''.join(recovery_completeness([summary])['paragraphs'])
    assert '不提供跨认领精确秒数' in paragraphs
    assert '不表示本地等待为零' in paragraphs
    summary['wait_accounting']['cross_claim_elapsed_available'] = True
    with pytest.raises(ValueError):
        validate_recovery_summary(summary)
