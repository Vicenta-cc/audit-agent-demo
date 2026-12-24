"""Offline contract tests: injected ledger facts do not represent platform acceptance."""
from copy import deepcopy
from pathlib import Path
import sys
import time

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
from test_scoped_execution import Harness
from audit_agent.scoped_execution import ScopedExecution
from audit_agent.crawler_route import CollectionRouteError


def runner(h, **kwargs):
    return ScopedExecution(h.store, h.plan, capture=h.capture, risk=h.risk, geo=h.geo,
        detail=h.detail, review=h.review, deliver=h.deliver,
        validate_geo=lambda *args: None, account=lambda query: 'legacy',
        rotate=lambda *args: 'legacy-replacement', stop=lambda: h.stop_now, **kwargs)


class Ledger:
    def __init__(self, h):
        self.h = h
        self.state = {'works': {}, 'attempts': {}}
        h.store.recovery_snapshot = lambda: deepcopy(self.state)

    def begin(self, occurrence, account):
        n = len(self.state['attempts']) + 1
        read_id, operation = 'read-' + str(n), 'operation-' + str(n)
        work_id, payload_hash = occurrence['occurrence_id'], 'a' * 64
        self.state['works'][work_id] = dict(payload_hash=payload_hash, descriptor={'phase': 'detail', 'input': {
            'geographic_execution_id': self.h.plan['execution_id'], 'occurrence_id': work_id}})
        self.state['attempts'][read_id] = dict(status='pending', phase='detail', effect='read',
            account_id=account, account_operation_token=operation, work_id=work_id,
            payload_hash=payload_hash)
        return self.h.store.begin_attempt(self.h.plan['execution_id'], work_id, 'begin-' + read_id,
            account, recovery_read_id=read_id, recovery_operation_token=operation,
            recovery_work_id=work_id, recovery_payload_hash=payload_hash)

    def failed(self, attempt):
        binding = attempt['recovery_binding']
        read = self.state['attempts'][binding['read_id']]
        read.update(status='settled', outcome='committed',
            settlement=dict(attempt_id=binding['read_id'], old_operation_ended=True, reconciled=True),
            disposition=dict(attempt_id=binding['read_id'], action='switch_account', reason='auth'),
            read_result={'receipt': dict(status='failed', effect='read', cleanup_complete=True,
                kind='auth_invalid', identity=dict(operation_token=binding['operation_token'],
                    attempt_id=binding['read_id'], account_id=attempt['account_id'], phase='detail',
                    payload_hash=binding['payload_hash']))})
        return read

    def succeeded(self, attempt):
        read = self.failed(attempt)
        read['read_result']['receipt'].update(status='success', kind='empty', code='READ_COMPLETE')
        read.pop('disposition')


def selected(tmp_path):
    h = Harness(tmp_path, rows={'A': [('x', '克拉玛依欠薪')], 'B': []}, task_limit=1)
    execution = runner(h)
    execution._capture_query(h.plan['queries'][0])
    reservation = h.store.reserve_next(h.plan['execution_id'], 'reserve')
    return h, Ledger(h), reservation['picks'][0]


def test_three_accounts_keep_candidate_and_historical_identity(tmp_path):
    h, ledger, occurrence = selected(tmp_path)
    attempts = []
    for account in ('A', 'B', 'C'):
        attempt = ledger.begin(occurrence, account)
        attempts.append(attempt)
        if account != 'C':
            ledger.failed(attempt)
            result = h.store.fail_recovery_read(h.plan['execution_id'], attempt['attempt_id'], 'fail-' + account)
            assert result['status'] == 'recovery_failed'
            assert h.store.fail_recovery_read(h.plan['execution_id'], attempt['attempt_id'], 'fail-' + account) == result
    state = h.store.load(h.plan['execution_id'], h.plan['plan_digest'])
    assert [state['attempts'][a['attempt_id']]['account_id'] for a in attempts] == ['A', 'B', 'C']
    assert len({a['attempt_id'] for a in attempts}) == 3
    assert all(a['capture_account'] == 'capture-account' for a in attempts)
    assert state['excluded_occurrences'] == []
    assert state['queries']['A']['auth_retries'] == 0
    assert state['reservations'][occurrence['occurrence_id']]['status'] == 'reserved'
    assert state['reservations'][occurrence['occurrence_id']]['attempt_id'] == attempts[-1]['attempt_id']
    assert state['queries']['A']['evaluations']


@pytest.mark.parametrize('mutation', [
    lambda r: r.update(status='unknown'),
    lambda r: r.update(outcome='unknown'),
    lambda r: r['read_result']['receipt'].update(effect='mutation'),
    lambda r: r['read_result']['receipt'].update(cleanup_complete=False),
    # Verification is conditionally retryable, not a forbidden receipt kind.
    # Its formal runner-to-Store barrier has separate positive/negative coverage
    # in test_geographic_verification_boundary.py.
    lambda r: r['read_result']['receipt'].update(kind='exit_changed'),
    lambda r: r['read_result']['receipt']['identity'].update(account_id='forged'),
    lambda r: r['settlement'].update(old_operation_ended=False),
    lambda r: r['settlement'].update(reconciled=False),
    lambda r: r['disposition'].update(action='wait_and_resume'),
    lambda r: r['disposition'].update(action='stop_or_defer'),
    lambda r: r.pop('disposition'),
])
def test_unresolved_or_hard_stop_cannot_release_reservation(tmp_path, mutation):
    h, ledger, occurrence = selected(tmp_path)
    attempt = ledger.begin(occurrence, 'A')
    mutation(ledger.failed(attempt))
    with pytest.raises(ValueError):
        h.store.fail_recovery_read(h.plan['execution_id'], attempt['attempt_id'], 'fail')
    state = h.store.load(h.plan['execution_id'], h.plan['plan_digest'])
    assert state['attempts'][attempt['attempt_id']]['status'] == 'collecting'
    assert state['reservations'][occurrence['occurrence_id']]['attempt_id'] == attempt['attempt_id']
    with pytest.raises(ValueError, match='unavailable'):
        ledger.begin(occurrence, 'B')


def test_missing_or_mismatched_ledger_cannot_begin(tmp_path):
    h, ledger, occurrence = selected(tmp_path)
    h.store.recovery_snapshot = lambda: {'attempts': {}, 'works': {}}
    with pytest.raises(ValueError, match='binding mismatch'):
        ledger.begin(occurrence, 'A')
    assert h.store.load(h.plan['execution_id'], h.plan['plan_digest'])['attempts'] == {}


def test_pending_shared_read_cannot_be_published_or_cleared_by_legacy_transition(tmp_path):
    h, ledger, occurrence = selected(tmp_path)
    attempt = ledger.begin(occurrence, 'A')
    execution = runner(h)
    receipt = execution.collection_receipt(attempt, occurrence['candidate'])
    with pytest.raises(ValueError, match='safely settled'):
        h.store.record_receipt(h.plan['execution_id'], attempt['attempt_id'], 'receipt', receipt)
    with pytest.raises(ValueError, match='shared recovery transition'):
        h.store.defer_attempt(h.plan['execution_id'], attempt['attempt_id'], 'defer', 'SUPPLEMENT_DEFERRED')
    with pytest.raises(ValueError, match='shared recovery transition'):
        h.store.fail_attempt(h.plan['execution_id'], attempt['attempt_id'], 'auth', 'auth')
    with pytest.raises(ValueError, match='safely settled'):
        h.store.fail_attempt(h.plan['execution_id'], attempt['attempt_id'], 'empty', 'empty')


def test_geographic_failure_commit_unknown_replays_original_token(tmp_path, monkeypatch):
    h, ledger, occurrence = selected(tmp_path)
    attempt = ledger.begin(occurrence, 'A')
    ledger.failed(attempt)
    commit = h.store._commit
    def lost_response(db):
        commit(db)
        raise OSError('lost commit response')
    monkeypatch.setattr(h.store, '_commit', lost_response)
    with pytest.raises(OSError):
        h.store.fail_recovery_read(h.plan['execution_id'], attempt['attempt_id'], 'exact-failure-token')
    monkeypatch.setattr(h.store, '_commit', commit)
    result = h.store.fail_recovery_read(h.plan['execution_id'], attempt['attempt_id'], 'exact-failure-token')
    assert result['status'] == 'recovery_failed'
    replacement = ledger.begin(occurrence, 'B')
    assert replacement['account_id'] == 'B' and replacement['attempt_id'] != attempt['attempt_id']


def test_custom_detail_owns_account_selection_and_preserves_receipt_pipeline(tmp_path):
    h = Harness(tmp_path, rows={'A': [('x', '克拉玛依欠薪')], 'B': []}, task_limit=1)
    ledger = Ledger(h)
    def collect(occurrence):
        for account in ('A', 'B'):
            attempt = ledger.begin(occurrence, account)
            ledger.failed(attempt)
            h.store.fail_recovery_read(h.plan['execution_id'], attempt['attempt_id'], 'fail-' + account)
        attempt = ledger.begin(occurrence, 'C')
        ledger.succeeded(attempt)
        return attempt, deepcopy(occurrence['candidate'])
    result = runner(h, collect_detail=collect).run()
    assert result['collected'] == result['handed_off'] == 1
    assert not [call for call in h.calls if call[0] == 'detail']
    state = h.store.load(h.plan['execution_id'], h.plan['plan_digest'])
    successful = next(a for a in state['attempts'].values() if a['status'] == 'settled')
    assert successful['account_id'] == 'C'
    assert next(iter(state['receipts'].values()))['attempt_id'] == successful['attempt_id']


def test_unknown_capture_keeps_original_claim_until_trusted_reconciliation(tmp_path):
    h = Harness(tmp_path, rows={'A': [('x', '克拉玛依欠薪')], 'B': []}, task_limit=1)
    execution = runner(h, reconcile_capture=lambda query: None)
    query = h.plan['queries'][0]
    execution.capture = lambda *args: (_ for _ in ()).throw(RuntimeError('unknown'))
    with pytest.raises(RuntimeError):
        execution._capture_query(query)
    assert execution._capture_query(query) == 'capture_requires_reconciliation'
    assert h.store.load(h.plan['execution_id'], h.plan['plan_digest'])['queries']['A']['status'] == 'capturing'
    execution.reconcile_capture = lambda query: h.capture(h.plan, query)
    assert execution._capture_query(query) is None
    assert h.store.load(h.plan['execution_id'], h.plan['plan_digest'])['queries']['A']['status'] == 'evaluated'


def test_recovery_callback_runs_before_unresolved_gate(tmp_path):
    h, ledger, occurrence = selected(tmp_path)
    attempt = ledger.begin(occurrence, 'A')
    called = []
    def reconcile():
        called.append(True)
        ledger.failed(attempt)
        h.store.fail_recovery_read(h.plan['execution_id'], attempt['attempt_id'], 'recover-fail')
    def collect(occurrence):
        attempt = ledger.begin(occurrence, 'B')
        ledger.succeeded(attempt)
        return attempt, deepcopy(occurrence['candidate'])
    result = runner(h, reconcile_recovery=reconcile, collect_detail=collect).run()
    assert called and result['handed_off'] == 1


def mixed_capture_source(tmp_path):
    from test_geographic_runtime_store import runtime_plan
    h = Harness(tmp_path)
    provenance = dict(schema_version=1, observation_id='observation', source_task_id='job',
        source_batch_id='batch', collected_at=time.time(), platform='dy', source_account_id='A',
        route_mode='legacy_direct', proxy_id='service-direct', binding_revision=1, config_revision=1,
        observed_exit_ip='192.0.2.1', observed_exit_at=time.time(), exit_generation=1,
        snapshot_digest='a' * 64, operation_id='route-A', lease_id='lease', lease_version=1,
        context_id='context')
    snapshot = dict(plan=runtime_plan(), queries={'q': {'capture_account': 'B'}})
    reservation = dict(query_id='q', occurrence={'candidate': {
        'raw_source': {'post': {'collection_route_provenance': provenance}}}})
    read = dict(phase='search', effect='read', status='settled', outcome='committed',
        account_id='A', route_id='route-A', work_id='search',
        read_result={'receipt': {'status': 'failed', 'effect': 'read', 'cleanup_complete': True}},
        settlement={'old_operation_ended': True, 'reconciled': True})
    work = {'descriptor': {'phase': 'search', 'input': {'geographic_execution_id': 'e', 'query_id': 'q'}}}
    state = {'attempts': {'search-A': read}, 'works': {'search': work}}
    h.store.recovery_snapshot = lambda: deepcopy(state)
    return h.store, snapshot, reservation, read, work


def test_mixed_capture_retains_item_source_account_not_final_batch_account(tmp_path):
    store, snapshot, reservation, _, _ = mixed_capture_source(tmp_path)
    assert snapshot['queries']['q']['capture_account'] == 'B'
    assert store._recovery_capture_account(snapshot, reservation) == 'A'


@pytest.mark.parametrize('corruption', ['missing', 'account', 'route', 'query', 'execution', 'pending'])
def test_confirmed_capture_source_requires_matching_settled_search(tmp_path, corruption):
    store, snapshot, reservation, read, work = mixed_capture_source(tmp_path)
    if corruption == 'missing':
        reservation['occurrence']['candidate'].clear()
    elif corruption in {'account', 'route'}:
        read['account_id' if corruption == 'account' else 'route_id'] = 'other'
    elif corruption in {'query', 'execution'}:
        work['descriptor']['input']['query_id' if corruption == 'query' else 'geographic_execution_id'] = 'other'
    else:
        read['status'] = 'pending'
    with pytest.raises((ValueError, CollectionRouteError)):
        store._recovery_capture_account(snapshot, reservation)
