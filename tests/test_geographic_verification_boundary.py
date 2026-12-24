"""Verification isolation precedes the geographic trusted-ledger projection.

Use real runner/account/ledger/Store paths and schema-valid terminal receipts;
the child, Route and model remain the existing offline fixtures. A bare kind
mutation in a synthetic settled Ledger cannot establish this safety contract.
"""
from copy import deepcopy
from dataclasses import asdict
import json
import os

import pytest

from test_geographic_unified_recovery import make_geo, Producer
from test_geographic_mention_pipeline import confirmed
from test_investigation_creation_conversation import creation_stack
from test_ruleset_proposal_presentation import content
from test_on_demand_accounts import pool_setup
from test_collection_recovery_runner import setup as recovery_setup
from backend.audit_agent.collection_recovery import (
    verification_isolation, verification_notification, verification_recorded,
)
from backend.audit_agent.collection_recovery_runner import RecoveryDeferred, _key
from backend.audit_agent.crawler_adapter import CrawlerVerificationError
from backend.audit_agent.crawler_read_operation import current_read_operation, CrawlerReadError


class VerificationOnce(Producer):
    def receipt(self, kw, failed):
        op = current_read_operation()
        if op.identity.phase != 'detail' or len(self.details) != 1:
            return super().receipt(kw, failed)
        op.environment(kw['account_id'])
        receipt = dict(version=1, identity=asdict(op.identity), status='failed',
            kind='verification', scope='account', code='ACCOUNT_VERIFY', cleanup_complete=True,
            producer_phase='detail', internal_startup_retries=0, effect='read')
        os.write(op.pass_fds[0], json.dumps(receipt).encode())
        op.capture_after_drain()
        op._adapter_returned = True
        raise CrawlerReadError(op)


def test_isolated_verification_retires_only_original_geographic_attempt(make_geo, monkeypatch):
    s, make = make_geo
    producer = VerificationOnce()
    geo, _ = make(producer)
    retired = []
    original = geo.store.fail_recovery_read

    def retire(execution_id, attempt_id, operation_id):
        attempt = geo.execution.snapshot()['attempts'][attempt_id]
        read_id = attempt['recovery_binding']['read_id']
        state = s.recovery.snapshot()
        assert verification_recorded(state, read_id)
        assert s.accounts.get(attempt['account_id'])['pause_reason'] == 'ACCOUNT_CHALLENGE'
        assert state['attempts'][read_id]['settlement']['old_operation_ended'] is True
        result = original(execution_id, attempt_id, operation_id)
        retired.append((attempt_id, deepcopy(state['attempts'][read_id])))
        return result

    monkeypatch.setattr(geo.store, 'fail_recovery_read', retire)
    report, output = geo.run()
    assert report['handed_off'] == 1 and output.contents
    assert len(retired) == 1 and len(producer.details) == 2
    accounts = [call['account_id'] for call in producer.details]
    assert len(set(accounts)) == 2 and set(accounts) <= set(s.ids)
    attempts = geo.execution.snapshot()['attempts']
    old = attempts[retired[0][0]]
    replacement, = [a for a in attempts.values() if a['status'] == 'settled']
    assert old['status'] == 'recovery_failed'
    assert old['occurrence_id'] == replacement['occurrence_id']
    assert old['capture_account'] == replacement['capture_account']
    assert old['account_id'] == accounts[0] and replacement['account_id'] == accounts[1]
    assert s.recovery.snapshot()['attempts'][old['recovery_binding']['read_id']] == retired[0][1]


@pytest.mark.parametrize('entry', ['detail', 'reconcile'])
@pytest.mark.parametrize('missing', ['notification', 'isolation', 'proof'])
def test_unproven_verification_blocks_geographic_retirement_and_next_read(
        make_geo, monkeypatch, entry, missing):
    s, make = make_geo
    producer = VerificationOnce()
    geo, _ = make(producer)
    notices = []

    def notify(claimed):
        notices.append(claimed.account['id'])
        if missing == 'notification':
            raise RuntimeError('unknown notification result')
        # Deliberately acknowledge without isolating the real account.

    if missing != 'proof':
        s.runner.on_verification = notify
        with pytest.raises(CrawlerVerificationError):
            geo.run()
    else:
        # Generate genuine notification/isolation/settlement first, then crash
        # before the next READ. Never fabricate a positive proof dictionary.
        original_disposition = s.recovery.record_disposition
        def crash(*args, **kwargs):
            raise RuntimeError('crash after verification settlement')
        monkeypatch.setattr(s.recovery, 'record_disposition', crash)
        with pytest.raises(RuntimeError, match='crash after verification settlement'):
            geo.run()
        monkeypatch.setattr(s.recovery, 'record_disposition', original_disposition)

    before = geo.execution.snapshot()
    attempt, = before['attempts'].values()
    read_id = attempt['recovery_binding']['read_id']
    assert attempt['status'] == 'collecting' and len(producer.details) == 1
    assert s.recovery.snapshot()['attempts'][read_id]['read_result']['receipt']['kind'] == 'verification'
    if missing == 'proof':
        assert verification_recorded(s.recovery.snapshot(), read_id)
        original_snapshot = s.recovery.snapshot
        def corrupt_proof():
            state = original_snapshot()
            state['progress_ids'][_key('verification-isolation', read_id)]['evidence_ref'] = 'corrupt'
            return state
        # Fault injection only: corrupt a real proof on read, including after
        # any attempted repair. Formal verification_recorded must reject it.
        monkeypatch.setattr(s.recovery, 'snapshot', corrupt_proof)
    else:
        assert s.recovery.snapshot()['attempts'][read_id]['status'] == 'pending'
        assert verification_notification(s.recovery.snapshot(), read_id) is (missing == 'isolation')
        assert not verification_isolation(s.recovery.snapshot(), read_id)
    assert not verification_recorded(s.recovery.snapshot(), read_id)
    recovery_before = s.recovery.snapshot()

    retire_calls = []
    def forbidden_retire():
        retire_calls.append(True)
        pytest.fail('unproven verification reached geographic retirement')
    monkeypatch.setattr(geo, '_retire_known_detail_reads', forbidden_retire)
    occurrence = before['reservations'][attempt['occurrence_id']]['occurrence']
    for _ in range(2):
        with pytest.raises((CrawlerVerificationError, RecoveryDeferred)):
            if entry == 'detail':
                geo.collect_detail(occurrence)
            else:
                geo.reconcile_recovery()
        assert geo.execution.snapshot() == before
        assert len(producer.details) == 1 and not retire_calls
        recovery_after = s.recovery.snapshot()
        assert recovery_after['launches'] == recovery_before['launches']
        assert set(recovery_after['attempts']) == set(recovery_before['attempts'])
        assert not verification_recorded(recovery_after, read_id)
    if missing != 'proof':
        assert notices == [attempt['account_id']]
