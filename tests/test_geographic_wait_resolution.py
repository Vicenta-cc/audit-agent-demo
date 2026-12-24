"""Offline safe WAIT resolution: durable READs and geographic attempts stay distinct."""
from copy import deepcopy
from dataclasses import asdict
import json
import os

import pytest

from test_geographic_recovery_execution import selected
from test_geographic_unified_recovery import make_geo, Producer
from test_geographic_mention_pipeline import confirmed
from test_investigation_creation_conversation import creation_stack
from test_ruleset_proposal_presentation import content
from test_on_demand_accounts import pool_setup
from test_collection_recovery_runner import setup as recovery_setup
from backend.audit_agent.collection_recovery import BudgetPlan
from backend.audit_agent.collection_recovery_runner import CollectionRecoveryRunner, RecoveryDeferred
from backend.audit_agent.crawler_adapter import CrawlOutput
from backend.audit_agent.crawler_read_operation import current_read_operation, CrawlerReadError


def resolved(read, binding):
    read['disposition'].update(action='wait_and_resume', reason='eligible_pool_unavailable')
    read['disposition_resolution'] = dict(attempt_id=binding['read_id'], account_id='B',
        auth_generation='new-generation', reason='authorized_pool_available')


def test_resolved_wait_releases_only_failed_attempt_preserving_history(tmp_path):
    h, ledger, occurrence = selected(tmp_path)
    attempt = ledger.begin(occurrence, 'A')
    read = ledger.failed(attempt)
    resolved(read, attempt['recovery_binding'])
    original = deepcopy(read)
    result = h.store.fail_recovery_read(h.plan['execution_id'], attempt['attempt_id'], 'retire')
    assert result['recovery_failure']['disposition'] == original['disposition']
    assert result['recovery_failure']['disposition_resolution'] == original['disposition_resolution']
    assert result['account_id'] == 'A' and read == original
    assert h.store.fail_recovery_read(h.plan['execution_id'], attempt['attempt_id'], 'retire') == result
    replacement = ledger.begin(occurrence, 'B')
    assert replacement['attempt_id'] != attempt['attempt_id']
    assert replacement['account_id'] == 'B' and replacement['capture_account'] == attempt['capture_account']


@pytest.mark.parametrize('corruption', [
    lambda r: r.pop('disposition_resolution'),
    lambda r: r['disposition_resolution'].update(attempt_id='other'),
    lambda r: r['disposition_resolution'].update(reason='shared_condition_recovered'),
    lambda r: r['disposition_resolution'].update(account_id=''),
    lambda r: r['disposition_resolution'].pop('auth_generation'),
    lambda r: r['disposition'].update(reason='read_result_unknown'),
    lambda r: r['disposition'].update(action='stop_or_defer'),
    lambda r: r['disposition'].update(attempt_id='other'),
    lambda r: r.update(status='pending'),
    lambda r: r.update(read_result=None),
    lambda r: r.update(outcome='unknown'),
    # Verification can resume after the formal runner proves account isolation;
    # see test_geographic_verification_boundary.py. Exit changes cannot resume.
    lambda r: r['read_result']['receipt'].update(kind='exit_changed'),
    lambda r: r['read_result']['receipt'].update(effect='mutation'),
    lambda r: r['read_result']['receipt'].update(cleanup_complete=False),
    lambda r: r['read_result']['receipt']['identity'].update(account_id='B'),
    lambda r: r['settlement'].update(attempt_id='other'),
    lambda r: r['settlement'].update(old_operation_ended=False),
    lambda r: r['settlement'].update(reconciled=False),
])
def test_resolution_cannot_bypass_safe_original_read(tmp_path, corruption):
    h, ledger, occurrence = selected(tmp_path)
    attempt = ledger.begin(occurrence, 'A')
    read = ledger.failed(attempt)
    resolved(read, attempt['recovery_binding'])
    corruption(read)
    assert not h.store._retryable_recovery_read(attempt, read, ledger.state)
    before = h.store.load(h.plan['execution_id'], h.plan['plan_digest'])
    with pytest.raises(ValueError, match='safe retry disposition'):
        h.store.fail_recovery_read(h.plan['execution_id'], attempt['attempt_id'], 'retire')
    assert h.store.load(h.plan['execution_id'], h.plan['plan_digest']) == before


@pytest.mark.parametrize('pool_size', [1, 2])
def test_reconstructed_runner_and_geographic_execution_resume_resolved_wait(make_geo, pool_size):
    s, make = make_geo
    with s.admission.connect() as db:
        db.execute('DELETE FROM collection_recovery_runs')
        db.execute('DELETE FROM collection_recovery_receipts')
    s.recovery.freeze('single-account-plan', BudgetPlan(3, tuple(s.ids[:pool_size]), 1))

    class StartupTwice(Producer):
        def run_detail(self, **kw):
            self.details.append(kw)
            op = current_read_operation()
            op.environment(kw['account_id'])
            failed = len(self.details) <= 2 * pool_size
            receipt = dict(version=1, identity=asdict(op.identity), status='failed' if failed else 'success',
                kind=('search_timeout' if pool_size == 1 else 'browser_start') if failed else 'empty',
                scope='unknown' if pool_size == 1 or not failed else 'browser',
                code=('PAGE_INITIALIZATION_TIMEOUT' if pool_size == 1 else 'BROWSER_START_FAILED') if failed else 'READ_COMPLETE', cleanup_complete=True,
                producer_phase=('homepage' if pool_size == 1 else 'browser_start') if failed else 'detail', internal_startup_retries=0, effect='read')
            os.write(op.pass_fds[0], json.dumps(receipt).encode())
            op.capture_after_drain()
            op._adapter_returned = True
            if failed:
                raise CrawlerReadError(op)
            return CrawlOutput('dy', [self.item(kw)], [], kw['save_root'])

    producer = StartupTwice()
    geo, _ = make(producer)
    with pytest.raises(RecoveryDeferred) as stopped:
        geo.run()
    assert stopped.value.reason == 'eligible_pool_unavailable'
    old_attempt = list(geo.execution.snapshot()['attempts'].values())[-1]
    old_read_id = old_attempt['recovery_binding']['read_id']
    old_read = deepcopy(s.recovery.snapshot()['attempts'][old_read_id])
    assert old_attempt['status'] == 'collecting'
    # No resolution: even the direct adapter cannot release this reservation.
    geo._retire_known_detail_reads()
    assert geo.execution.snapshot()['attempts'][old_attempt['attempt_id']] == old_attempt
    # Fixture-only credential-generation update; no login or platform call.
    s.accounts.save_douyin_auth_state(s.ids[0], s.pool.cipher.encrypt({'cookies': []}))
    s.runner = CollectionRecoveryRunner(s.pool, s.recovery, s.health, s.runner.root,
        s.route, s.health.checkpoint, clock_ms=lambda: s.clock[0], sleep=s.pool.sleep)
    s.runner.reconcile()
    fresh_geo, _ = make(producer)
    report, output = fresh_geo.run()
    assert report['handed_off'] == 1 and len(output.contents) == 1
    assert len(producer.details) == 2 * pool_size + 1 and len(producer.searches) == 1
    attempts = fresh_geo.execution.snapshot()['attempts']
    assert attempts[old_attempt['attempt_id']]['status'] == 'recovery_failed'
    successful = next(a for a in attempts.values() if a['status'] == 'settled')
    assert successful['attempt_id'] != old_attempt['attempt_id']
    if pool_size == 2:
        assert successful['account_id'] != old_attempt['account_id']
    assert successful['capture_account'] == old_attempt['capture_account']
    ledger = s.recovery.snapshot()
    assert ledger['attempts'][old_read_id]['disposition'] == old_read['disposition']
    assert ledger['attempts'][old_read_id]['auth_generation'] == old_read['auth_generation']
    assert ledger['attempts'][successful['recovery_binding']['read_id']]['auth_generation'] != old_read['auth_generation']
    assert fresh_geo.run()[0] == report
    assert len(producer.details) == 2 * pool_size + 1


@pytest.mark.parametrize('corruption', ['none', 'missing_proof', 'wrong_probe', 'wrong_key', 'not_recovered', 'cooldown', 'exit_changed'])
def test_shared_wait_requires_exact_trusted_global_recovery(tmp_path, corruption):
    h, ledger, occurrence = selected(tmp_path)
    attempt = ledger.begin(occurrence, 'A')
    read = ledger.failed(attempt)
    read['read_result']['receipt']['kind'] = 'rate_limit'
    read['disposition'].update(action='wait_and_resume', reason='shared_resource_cooldown')
    read['disposition_resolution'] = dict(reason='shared_condition_recovered',
        shared_key='shared-key', evidence_ref='trusted-probe')
    proof = dict(shared_key='shared-key', probe_receipt='trusted-probe', recovered=True)
    ledger.state['shared_recoveries'] = {'shared-key': proof}
    ledger.state['shared_cooldowns'] = {}
    if corruption == 'missing_proof':
        ledger.state['shared_recoveries'].clear()
    elif corruption == 'wrong_probe':
        proof['probe_receipt'] = 'different'
    elif corruption == 'wrong_key':
        proof['shared_key'] = 'different'
    elif corruption == 'not_recovered':
        proof['recovered'] = False
    elif corruption == 'cooldown':
        ledger.state['shared_cooldowns']['other'] = 1
    elif corruption == 'exit_changed':
        # A shared probe cannot resolve a changed fixed exit. Verification's
        # independent notification/isolation barrier is tested through the runner.
        read['read_result']['receipt']['kind'] = 'exit_changed'
    if corruption != 'none':
        assert not h.store._retryable_recovery_read(attempt, read, ledger.state)
        with pytest.raises(ValueError, match='safe retry disposition'):
            h.store.fail_recovery_read(h.plan['execution_id'], attempt['attempt_id'], 'retire')
    else:
        result = h.store.fail_recovery_read(h.plan['execution_id'], attempt['attempt_id'], 'retire')
        assert result['recovery_failure']['disposition_resolution'] == read['disposition_resolution']
        assert ledger.begin(occurrence, 'B')['account_id'] == 'B'


def test_real_shared_probe_resolution_resumes_geographic_detail(make_geo):
    s, make = make_geo

    class RateLimitedOnce(Producer):
        def run_detail(self, **kw):
            if self.details:
                return super().run_detail(**kw)
            self.details.append(kw)
            op = current_read_operation()
            op.environment(kw['account_id'])
            receipt = dict(version=1, identity=asdict(op.identity), status='failed', kind='rate_limit',
                scope='shared', code='HTTP_429', cleanup_complete=True, producer_phase='detail',
                internal_startup_retries=0, effect='read')
            os.write(op.pass_fds[0], json.dumps(receipt).encode())
            op.capture_after_drain()
            op._adapter_returned = True
            raise CrawlerReadError(op)

    producer = RateLimitedOnce()
    geo, _ = make(producer)
    with pytest.raises(RecoveryDeferred) as stopped:
        geo.run()
    assert stopped.value.reason == 'shared_resource_cooldown'
    attempt, = geo.execution.snapshot()['attempts'].values()
    geo._retire_known_detail_reads()
    assert geo.execution.snapshot()['attempts'][attempt['attempt_id']]['status'] == 'collecting'
    # Explicit offline trusted-probe substitute; production has no implicit probe.
    probes = []
    def trusted_probe(key):
        probes.append(key)
        return 'offline-trusted-probe'
    s.runner = CollectionRecoveryRunner(s.pool, s.recovery, s.health, s.runner.root,
        s.route, s.health.checkpoint, probe_shared=trusted_probe,
        clock_ms=lambda: s.clock[0], sleep=s.pool.sleep)
    s.runner.reconcile()
    state = s.recovery.snapshot()
    read = state['attempts'][attempt['recovery_binding']['read_id']]
    resolution = read['disposition_resolution']
    assert resolution['reason'] == 'shared_condition_recovered'
    assert state['shared_recoveries'][resolution['shared_key']]['probe_receipt'] == resolution['evidence_ref']
    fresh_geo, _ = make(producer)
    assert fresh_geo.run()[0]['handed_off'] == 1
    assert len(probes) == 1 and len(producer.details) == 2
    assert fresh_geo.execution.snapshot()['attempts'][attempt['attempt_id']]['status'] == 'recovery_failed'
