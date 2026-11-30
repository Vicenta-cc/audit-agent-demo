"""Current-claim recovery, cumulative waits and atomic READ accounting offline."""
import json

import pytest

from tests.test_on_demand_accounts import pool_setup
from tests.test_collection_recovery_runner import setup, producer, SUCCESS
from tests.test_collection_recovery_reconcile import pending
from tests.test_collection_recovery_store import ledger, replace_claim
from tests.test_collection_recovery_work_binding import prepare, record
from backend.audit_agent.collection_recovery import Action, FailureKind
from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
from backend.audit_agent.collection_recovery_store import RecoveryBlocked, RecoveryCommitUnknown


@pytest.mark.parametrize('kind', ['empty', 'auth_invalid'])
def test_reconcile_original_result_and_account_once_without_new_read(setup, kind):
    s = setup
    _, token = pending(s, kind)
    s.recovery.wait('interrupted', event='begin', now_ms=s.clock[0], reason='reconcile_original_attempt')
    s.clock[0] += 2000
    s.runner.reconcile()
    state = s.recovery.snapshot()
    assert state['attempts']['attempt']['status'] == 'settled'
    assert state['launches'] == 1 and state['wait_used_ms'] == 2000 and state['active_wait'] is None
    assert state['auth_failures'] == (kind == 'auth_invalid')
    assert s.accounts.get_account_operation(token)['state'] == ('completed' if kind == 'empty' else 'auth_failed')
    s.runner.reconcile()
    assert s.recovery.snapshot() == state
    if kind == 'empty':
        output = s.runner.read('work', 'search', {}, lambda *a: pytest.fail('must reuse exact result'))
        assert output.contents == []


def test_read_finish_commit_unknown_is_reconciled_without_double_auth_debit(ledger, monkeypatch):
    prepare(ledger)
    record(ledger, success=False)
    original = ledger._commit
    def lost_ack(db):
        original(db)
        raise RuntimeError('offline lost COMMIT reply')
    monkeypatch.setattr(ledger, '_commit', lost_ack)
    with pytest.raises(RecoveryCommitUnknown) as caught:
        ledger.finish_read('finish', 'attempt', exit_id='fixed-exit')
    assert ledger.receipt(caught.value.operation_token, caught.value.payload_hash)['status'] == 'settled'
    newer = replace_claim(ledger)
    assert newer.finish_read('finish', 'attempt', exit_id='fixed-exit')['replayed']
    assert newer.snapshot()['auth_failures'] == 1 and newer.snapshot()['launches'] == 1


def test_old_partial_auth_charge_is_not_recharged_during_finish(ledger):
    prepare(ledger)
    record(ledger, success=False)
    ledger.auth_failure('legacy-auth-charge', account_id='A', auth_generation='g1', cooldown_until_ms=200)
    ledger.finish_read('finish', 'attempt', exit_id='fixed-exit')
    assert ledger.snapshot()['auth_failures'] == 1


def test_shared_probe_resolves_durable_wait_without_changing_original_decision(setup):
    s = setup
    failure = ('network', 'browser', 'search', 'NETWORK_LOCAL')
    read = producer(s, [failure, failure, SUCCESS])
    with pytest.raises(RecoveryDeferred):
        s.runner.read('work', 'search', {}, read)
    before = s.recovery.snapshot()
    decisions = {k: a.get('disposition') for k, a in before['attempts'].items()}
    with pytest.raises(RecoveryDeferred):
        s.runner.reconcile()
    assert len(s.calls) == 2
    s.clock[0] += 3000
    s.runner.probe_shared = lambda key: 'trusted-offline-fixed-exit-probe'
    s.runner.reconcile()
    after = s.recovery.snapshot()
    assert not after['shared_cooldowns'] and after['active_wait'] is None
    assert after['wait_used_ms'] == 3000
    assert {k: a.get('disposition') for k, a in after['attempts'].items()} == decisions
    assert any(a.get('disposition_resolution') for a in after['attempts'].values())
    assert s.runner.read('work', 'search', {}, read).contents == [{'id': 'one'}]
    assert len(s.calls) == 3


def test_missing_shared_proof_waits_bounded_without_rotating_or_refill(setup):
    s = setup
    read = producer(s, [('rate_limit', 'shared', 'search', 'HTTP_429')])
    with pytest.raises(RecoveryDeferred):
        s.runner.read('work', 'search', {}, read)
    before = s.recovery.snapshot()
    s.runner.sleep = lambda delay: s.clock.__setitem__(0, s.clock[0] + 3_600_000)
    with pytest.raises(RecoveryDeferred) as caught:
        s.runner.wait_for_resume('shared_resource_cooldown')
    assert caught.value.reason == 'wait_budget_exhausted'
    after = s.recovery.snapshot()
    assert after['wait_used_ms'] == 3_600_000 and after['launches'] == before['launches'] == 1
    assert after['plan'] == before['plan'] and len(s.calls) == 1


def test_unrelated_shared_proof_cannot_release_wait(ledger):
    with pytest.raises(RecoveryBlocked):
        ledger.clear_shared('unrelated', shared_key='missing', probe_receipt='probe', recovered=True)


def test_wait_cancelled_before_reconcile_never_mutates_budget(setup):
    s = setup
    before = s.recovery.snapshot()
    def cancel():
        raise RuntimeError('offline task cancelled')
    s.runner.check = cancel
    with pytest.raises(RuntimeError, match='cancelled'):
        s.runner.wait_for_resume('account_pool')
    assert s.recovery.snapshot() == before


@pytest.mark.parametrize('reason', ['database_commit_unknown', 'geographic_success_identity_unresolved'])
def test_unproved_business_or_commit_result_does_not_busy_reenter_pipeline(setup, reason):
    s = setup
    sleeps = []
    def pause(delay):
        sleeps.append(delay)
        s.clock[0] += 3_600_000
    s.runner.sleep = pause
    with pytest.raises(RecoveryDeferred) as caught:
        s.runner.wait_for_resume(reason)
    assert caught.value.reason == 'wait_budget_exhausted'
    assert sleeps == [1.0] and s.recovery.snapshot()['launches'] == 0


def test_settled_success_artifact_is_rechecked_before_automatic_resume(setup):
    s = setup
    s.runner.read('work', 'search', {}, producer(s, [SUCCESS]))
    state = s.recovery.snapshot()
    from pathlib import Path
    path = Path(next(iter(state['attempts'].values()))['read_result']['output_ref'])
    path.write_text('corrupted offline artifact')
    with pytest.raises(RecoveryDeferred) as caught:
        s.runner.reconcile()
    assert caught.value.reason == 'output_reconciliation_required'
    assert len(s.calls) == 1


def test_independent_process_committed_finish_survives_crash_and_claim_replacement(ledger):
    import subprocess
    import sys
    prepare(ledger)
    record(ledger, success=False)
    script = '''import os,sys
from backend.audit_agent.collection_recovery_store import CollectionRecoveryStore
s=CollectionRecoveryStore(sys.argv[1],'run','old',local_health_check=lambda:None)
s.finish_read('finish','attempt',exit_id='fixed-exit')
os._exit(73)
'''
    child = subprocess.run([sys.executable, '-c', script, str(ledger.db_path)], timeout=10)
    assert child.returncode == 73
    new = replace_claim(ledger)
    assert new.finish_read('finish', 'attempt', exit_id='fixed-exit')['replayed']
    assert new.snapshot()['auth_failures'] == 1 and new.snapshot()['launches'] == 1


def test_unknown_verification_notification_keeps_original_account_pending(setup):
    from backend.audit_agent.crawler_adapter import CrawlerVerificationError
    s = setup
    def unknown_notice(claimed):
        assert s.accounts.get_account_operation(claimed.operation.token)['state'] == 'pending'
        raise RuntimeError('offline notification acknowledgement lost')
    s.runner.on_verification = unknown_notice
    with pytest.raises(CrawlerVerificationError):
        s.runner.read('work', 'search', {}, producer(s, [('verification', 'account', 'search', 'PLATFORM_VERIFICATION_REQUIRED')]))
    attempt = next(iter(s.recovery.snapshot()['attempts'].values()))
    assert s.accounts.get_account_operation(attempt['account_operation_token'])['state'] == 'pending'


def exhaust_browser_candidates(s):
    read = producer(s, [('browser_start', 'browser', 'browser_start', 'BROWSER_START_FAILED')])
    with pytest.raises(RecoveryDeferred) as caught:
        s.runner.read('work', 'search', {}, read)
    assert caught.value.reason == 'eligible_pool_unavailable'
    state = s.recovery.snapshot()
    assert state['launches'] == 6 and len(set(s.calls)) == 3
    return state


def test_pool_wait_requires_recovery_of_each_accounts_own_generation(setup):
    s = setup
    before = exhaust_browser_candidates(s)
    assert len({a['auth_generation'] for a in before['attempts'].values()}) == 3
    for _ in range(2):
        with pytest.raises(RecoveryDeferred) as caught:
            s.runner.reconcile()
        assert caught.value.reason == 'eligible_pool_unavailable'
    after = s.recovery.snapshot()
    assert after['launches'] == 6 and after['local_retries'] == 3
    assert after['active_wait'] is not None
    assert not any(a.get('disposition_resolution') for a in after['attempts'].values())
    last_id, last = max(after['attempts'].items(), key=lambda pair: pair[1]['sequence'])
    first = min(after['attempts'].values(), key=lambda a: a['sequence'])
    with pytest.raises(RecoveryBlocked, match='prerequisites'):
        s.recovery.resume_pool_disposition('invalid-resolution', last_id,
            account_id=first['account_id'], auth_generation=first['auth_generation'])


@pytest.mark.parametrize('refresh_position', [0, 1, 2])
def test_pool_recovery_launches_only_refreshed_candidate_and_preserves_budget(setup, refresh_position):
    from backend.audit_agent.collection_recovery_runner import CollectionRecoveryRunner
    s = setup
    before = exhaust_browser_candidates(s)
    failed_order = list(dict.fromkeys(s.calls))
    refreshed = failed_order[refresh_position]
    # Stand-in for a completed credential refresh, never a real login.
    s.accounts.save_douyin_auth_state(refreshed, s.pool.cipher.encrypt({'cookies': [{'name': 'fresh'}]}))
    s.clock[0] += 2000
    s.runner.reconcile()
    # Reconstruct the process-local controller to prove the decision survives.
    s.runner = CollectionRecoveryRunner(s.pool, s.recovery, s.health, s.runner.root,
        s.route, s.health.checkpoint, clock_ms=lambda: s.clock[0], sleep=s.pool.sleep)
    s.runner.reconcile()
    result = s.runner.read('work', 'search', {}, producer(s, [SUCCESS]))
    assert result.contents == [{'id': 'one'}]
    assert s.calls[-1] == refreshed and len(s.calls) == 7
    after = s.recovery.snapshot()
    assert after['launches'] == before['launches'] + 1
    assert after['local_retries'] == before['local_retries'] == 3
    assert after['plan'] == before['plan'] and after['wait_used_ms'] == 2000
    for attempt_id, attempt in before['attempts'].items():
        assert after['attempts'][attempt_id]['disposition'] == attempt['disposition']


def test_pool_rechecks_failed_generation_after_acquiring_account_fd(pool_setup, monkeypatch):
    from contextlib import contextmanager
    from backend.audit_agent import on_demand_accounts as module
    s = pool_setup
    original = module.account_lease
    stale = s.accounts.get(s.ids[0])
    failed_generation = module.account_auth_generation(stale)
    s.accounts.save_douyin_auth_state(s.ids[0], s.pool.cipher.encrypt({'cookies': [{'name': 'fresh'}]}))
    @contextmanager
    def changed_under_lock(platform, account_id, **kwargs):
        with original(platform, account_id, **kwargs) as acquired:
            if acquired and account_id == s.ids[0]:
                # Fault injection: the scan's apparent refresh is no longer true.
                with s.accounts._connect() as db:
                    db.execute('UPDATE crawler_accounts SET auth_state_revision=? WHERE id=?',
                               (stale['auth_state_revision'], account_id))
            yield acquired
    monkeypatch.setattr(module, 'account_lease', changed_under_lock)
    with s.pool.claim('generation-race', exclude_generations={(s.ids[0], failed_generation)}) as claimed:
        assert claimed.account['id'] != s.ids[0]
        claimed.operation.confirm_success()


def test_refreshed_candidate_failure_does_not_refund_local_retry_or_resolve_itself(setup):
    s = setup
    before = exhaust_browser_candidates(s)
    refreshed = s.calls[0]
    s.accounts.save_douyin_auth_state(refreshed, s.pool.cipher.encrypt({'cookies': [{'name': 'fresh'}]}))
    s.runner.reconcile()
    with pytest.raises(RecoveryDeferred) as caught:
        s.runner.read('work', 'search', {}, producer(s,
            [('browser_start', 'browser', 'browser_start', 'BROWSER_START_FAILED')]))
    assert caught.value.reason == 'eligible_pool_unavailable'
    assert len(s.calls) == 7 and s.calls[-1] == refreshed
    with pytest.raises(RecoveryDeferred) as caught:
        s.runner.reconcile()
    assert caught.value.reason == 'eligible_pool_unavailable'
    after = s.recovery.snapshot()
    assert after['launches'] == 7 and after['local_retries'] == before['local_retries'] == 3
    assert after['plan'] == before['plan']
