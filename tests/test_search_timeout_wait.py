"""Offline historical search-timeout WAIT reconciliation and atomicity."""
from copy import deepcopy
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest

from tests.test_on_demand_accounts import pool_setup
from tests.test_collection_recovery_runner import setup, producer, SUCCESS
from tests.test_collection_local_wait_runner import local_freeze, local
from tests.test_cleanup_renewal_isolation import independent_writer
from backend.audit_agent.collection_recovery import Action, Decision
from backend.audit_agent.collection_recovery_runner import CollectionRecoveryRunner, RecoveryDeferred
from backend.audit_agent.collection_recovery_store import CollectionRecoveryStore
from backend.investigation_creation.errors import LeaseLostError

TIMEOUT = ('search_timeout', 'unknown', 'search', 'READ_TIMEOUT')


def seed_wait(s, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(s.runner, '_decision', lambda *args: Decision(
            Action.WAIT_AND_RESUME, 'fault_scope_unconfirmed', 'classify_local_or_shared_failure'))
        with pytest.raises(RecoveryDeferred) as stopped:
            s.runner.read('keyword', 'search', {}, producer(s, [TIMEOUT]))
        assert stopped.value.reason == 'fault_scope_unconfirmed'
    before = s.recovery.snapshot()
    attempt_id, attempt = next((key, value) for key, value in before['attempts'].items()
                               if value.get('work_id') == 'keyword')
    assert attempt['status'] == 'settled' and attempt['read_result']['receipt']['code'] == 'READ_TIMEOUT'
    return attempt_id, deepcopy(attempt)


def rebuild(s):
    s.runner = CollectionRecoveryRunner(s.pool, s.recovery, s.health, s.runner.root,
        s.route, s.health.checkpoint, clock_ms=lambda: s.clock[0], sleep=s.pool.sleep,
        wait_policy='claim_local_v1')


def resolution_write(s, attempt_id, attempt):
    return s.runner._write(s.recovery.record_disposition, 'resolve-' + attempt_id,
        attempt_id, action=Action.RETRY_CURRENT, reason='bounded_search_timeout_retry',
        reconciled_wait=attempt['read_result'])


def assert_resolution(s, attempt_id, before):
    state = s.recovery.snapshot()
    after = state['attempts'][attempt_id]
    assert {key: after[key] for key in before} == before
    resolution = after['disposition_resolution']
    assert resolution['reason'] == 'search_timeout_reconciled'
    assert resolution['decision']['action'] == Action.RETRY_CURRENT.value
    assert resolution['evidence_ref'] == before['read_result']['output_ref']
    assert resolution['output_sha256'] == before['read_result']['output_sha256']
    assert resolution['resolved_by_claim'] == s.recovery.claim_token
    assert state['local_retries'] == 1 and state['launches'] == 1
    return deepcopy(resolution)


@pytest.mark.parametrize('entry', ['reconcile', 'wait_for_resume'])
def test_historical_wait_resolves_without_read_then_resumes_same_account(local, monkeypatch, entry):
    s = local
    attempt_id, before = seed_wait(s, monkeypatch)
    if entry == 'reconcile':
        s.runner.reconcile()
    else:
        s.runner.wait_for_resume('fault_scope_unconfirmed')
    assert_resolution(s, attempt_id, before)
    assert s.calls == [s.ids[0]]
    assert s.runner.read('keyword', 'search', {}, producer(s, [SUCCESS])).contents
    assert s.calls == [s.ids[0], s.ids[0]]
    assert s.recovery.snapshot()['launches'] == 2


def test_replacement_claim_resolves_original_evidence_without_rewriting_identity(local, monkeypatch):
    s = local
    attempt_id, before = seed_wait(s, monkeypatch)
    with s.admission.connect() as db:
        db.execute("UPDATE investigation_runs SET claim_token='replacement' WHERE id='run'")
        db.execute("UPDATE task_admissions SET execution_token='replacement' WHERE task_id='run'")
    s.health = SimpleNamespace(run_id='run', claim_token='replacement',
        store=s.health.store, deadline=s.health.deadline, check=lambda: None)
    s.pool.health = s.health

    def checkpoint():
        with sqlite3.connect(s.recovery.db_path) as db:
            valid = db.execute("SELECT 1 FROM investigation_runs WHERE id='run' AND claim_token='replacement' AND status='RUNNING'").fetchone()
        if not valid:
            raise LeaseLostError('claim replaced')

    s.health.checkpoint = checkpoint
    s.recovery = CollectionRecoveryStore(s.recovery.db_path, 'run', 'replacement', local_health_check=s.health.check)
    s.pool.recovery = s.recovery
    s.pool.execution = (s.admission, 'run', 'replacement')
    rebuild(s)
    s.runner.reconcile()
    assert_resolution(s, attempt_id, before)
    assert s.runner.read('keyword', 'search', {}, producer(s, [SUCCESS])).contents
    assert s.calls == [s.ids[0], s.ids[0]]
    attempts = sorted(s.recovery.snapshot()['attempts'].values(), key=lambda a: a['sequence'])
    assert attempts[0]['settled_by_claim'] == 'claim'
    assert attempts[1]['settled_by_claim'] == 'replacement'


def test_resolution_replays_after_runner_crash_without_double_charge(local, monkeypatch):
    s = local
    attempt_id, before = seed_wait(s, monkeypatch)
    resolution_write(s, attempt_id, before)
    first = assert_resolution(s, attempt_id, before)
    rebuild(s)
    resolution_write(s, attempt_id, before)
    s.runner.reconcile()
    assert assert_resolution(s, attempt_id, before) == first
    assert s.calls == [s.ids[0]]


def test_independent_sqlite_writer_blocks_resolution_then_single_debit(local, monkeypatch):
    s = local
    attempt_id, before = seed_wait(s, monkeypatch)
    writer = independent_writer(s.recovery.db_path)
    writer.__enter__()
    released = False
    original_sleep = s.runner.local_wait._sleep

    def release(seconds):
        nonlocal released
        if not released:
            writer.__exit__(None, None, None)
            released = True
        original_sleep(seconds)

    s.runner.local_wait._sleep = release
    try:
        resolution_write(s, attempt_id, before)
    finally:
        if not released:
            writer.__exit__(None, None, None)
    assert released
    assert_resolution(s, attempt_id, before)
    resolution_write(s, attempt_id, before)
    assert_resolution(s, attempt_id, before)
    assert s.calls == [s.ids[0]]


@pytest.mark.parametrize('committed', [False, True])
def test_resolution_unknown_commit_never_reexecutes_mutation(local, monkeypatch, committed):
    s = local
    attempt_id, before = seed_wait(s, monkeypatch)
    commits = []

    def unknown(db):
        commits.append(True)
        if committed:
            db.commit()
        raise sqlite3.OperationalError('offline lost commit acknowledgement')

    with monkeypatch.context() as patch:
        patch.setattr(s.recovery, '_commit', unknown)
        if committed:
            resolution_write(s, attempt_id, before)
        else:
            with pytest.raises(RecoveryDeferred) as stopped:
                resolution_write(s, attempt_id, before)
            assert stopped.value.reason == 'database_commit_unknown'
    assert len(commits) == 1
    if committed:
        assert_resolution(s, attempt_id, before)
        rebuild(s)
        s.runner.reconcile()
        assert_resolution(s, attempt_id, before)
    else:
        state = s.recovery.snapshot()
        assert state['attempts'][attempt_id] == before and state['local_retries'] == 0
        rebuild(s)
        with pytest.raises(RecoveryDeferred):
            s.runner.read('keyword', 'search', {}, lambda *a: pytest.fail('unknown commit launched READ'))
    assert s.calls == [s.ids[0]]


@pytest.mark.parametrize('fault', ['hash', 'pending_cleanup', 'cancelled', 'claim_lost'])
def test_unproven_or_unsafe_wait_never_resolves_or_reads(local, monkeypatch, fault):
    s = local
    attempt_id, before = seed_wait(s, monkeypatch)
    if fault == 'hash':
        path = Path(before['read_result']['output_ref'])
        path.write_text(path.read_text() + ' ')
    elif fault == 'pending_cleanup':
        s.accounts.begin_account_operation(s.ids[0], 'still-pending', job_id=s.pool.job_id,
            owner_id=s.owners[0], begin_nonce='pending-nonce')
    elif fault == 'cancelled':
        def cancelled():
            raise LeaseLostError('cancelled')
        s.runner.check = cancelled
    else:
        with s.admission.connect() as db:
            db.execute("UPDATE investigation_runs SET claim_token='another' WHERE id='run'")
    with pytest.raises((RecoveryDeferred, LeaseLostError)):
        s.runner.reconcile()
    # Read the old claim's ledger without granting it fresh mutation authority.
    with s.admission.connect() as db:
        db.execute("UPDATE investigation_runs SET claim_token='claim' WHERE id='run'")
    state = s.recovery.snapshot()
    assert state['attempts'][attempt_id] == before
    assert state['local_retries'] == 0 and state['launches'] == 1
    assert s.calls == [s.ids[0]]


def test_historical_timeout_exhausted_pool_waits_for_new_generation_without_refill(local, monkeypatch):
    from backend.audit_agent.collection_recovery import effective_disposition
    s = local
    r = s.recovery.snapshot()['plan']['short_retry_limit']
    terminal_call = len(s.ids) * (r + 1)
    decide = s.runner._decision

    def old_last_wait(*args):
        if len(s.calls) == terminal_call:
            return Decision(Action.WAIT_AND_RESUME, 'fault_scope_unconfirmed',
                            'classify_local_or_shared_failure')
        return decide(*args)

    with monkeypatch.context() as patch:
        patch.setattr(s.runner, '_decision', old_last_wait)
        with pytest.raises(RecoveryDeferred) as stopped:
            s.runner.read('keyword', 'search', {}, producer(s, [TIMEOUT]))
        assert stopped.value.reason == 'fault_scope_unconfirmed'
    before = s.recovery.snapshot()
    last_id, last = max(before['attempts'].items(), key=lambda pair: pair[1]['sequence'])
    assert before['local_retries'] == len(s.ids) * r
    assert before['launches'] == terminal_call
    with pytest.raises(RecoveryDeferred) as stopped:
        s.runner.reconcile()
    assert stopped.value.reason == 'eligible_pool_unavailable'
    resolved = s.recovery.snapshot()['attempts'][last_id]
    assert effective_disposition(resolved)['reason'] == 'fault_scope_unconfirmed'
    assert 'disposition_resolution' not in resolved
    assert resolved['disposition'] == last['disposition']
    assert resolved['read_result'] == last['read_result']
    assert len(s.calls) == terminal_call
    old_generation = next(a['auth_generation'] for a in before['attempts'].values()
                          if a['account_id'] == s.ids[0])
    # A verified credential refresh is simulated only in the private account DB.
    s.accounts.save_douyin_auth_state(s.ids[0], s.pool.cipher.encrypt({'cookies': [{'name': 'fresh'}]}))
    s.runner.reconcile()
    resumed = s.recovery.snapshot()
    after = resumed['attempts'][last_id]
    assert effective_disposition(after)['action'] == Action.SWITCH_ACCOUNT.value
    assert {key: after[key] for key in last} == last
    assert resumed['local_retries'] == before['local_retries']
    assert resumed['plan'] == before['plan'] and resumed['launch_limit'] == before['launch_limit']
    assert s.runner.read('keyword', 'search', {}, producer(s, [SUCCESS])).contents
    final = s.recovery.snapshot()
    assert final['launches'] == terminal_call + 1 and s.calls[-1] == s.ids[0]
    newest = max(final['attempts'].values(), key=lambda a: a['sequence'])
    assert newest['auth_generation'] != old_generation
    assert final['local_retries'] == before['local_retries']
    assert final['plan'] == before['plan'] and final['launch_limit'] == before['launch_limit']


def test_resolution_upgrades_record_protocol_only_and_later_writes_preserve_it(local, monkeypatch):
    s = local
    attempt_id, before = seed_wait(s, monkeypatch)

    def protocol():
        with sqlite3.connect(s.recovery.db_path) as db:
            return db.execute("SELECT protocol FROM collection_recovery_runs WHERE run_id='run'").fetchone()[0]

    initial = s.recovery.snapshot()
    assert protocol() == 1 and initial['plan']['protocol_version'] == 1
    resolution_write(s, attempt_id, before)
    assert protocol() == 2
    s.recovery.record_busy_scan('later-write')
    assert protocol() == 2
    assert s.recovery.snapshot()['plan'] == initial['plan']
    assert s.recovery.snapshot()['launch_limit'] == initial['launch_limit']


@pytest.mark.parametrize('has_resolution,protocol', [(True, 1), (False, 2), (False, 3)])
def test_record_shape_protocol_mismatch_is_rejected(local, monkeypatch, has_resolution, protocol):
    from backend.audit_agent.collection_recovery_store import RecoveryConflict
    s = local
    attempt_id, before = seed_wait(s, monkeypatch)
    if has_resolution:
        resolution_write(s, attempt_id, before)
    with sqlite3.connect(s.recovery.db_path) as db:
        db.execute("UPDATE collection_recovery_runs SET protocol=? WHERE run_id='run'", (protocol,))
    with pytest.raises(RecoveryConflict, match='protocol'):
        s.recovery.snapshot()
    assert s.calls == [s.ids[0]]


def test_exhausted_launch_cap_resolves_old_wait_to_reported_stop_without_read(local, monkeypatch):
    from backend.audit_agent.collection_recovery import effective_disposition
    from backend.audit_agent.collection_recovery_reporting import summarize_recovery
    s = local
    initial = s.recovery.snapshot()
    # Consume the real frozen allowance with independently identified work READs.
    # Each has a typed failed receipt and settled operation; no cap/state is edited.
    with monkeypatch.context() as patch:
        patch.setattr(s.runner, '_decision', lambda *args: Decision(
            Action.STOP_OR_DEFER, 'request_budget_exhausted'))
        for index in range(initial['launch_limit'] - 1):
            with pytest.raises(RecoveryDeferred) as stopped:
                s.runner.read('other-work-' + str(index), 'search', {}, producer(s, [TIMEOUT]))
            assert stopped.value.reason == 'request_budget_exhausted'
    attempt_id, before = seed_wait(s, monkeypatch)
    exhausted = s.recovery.snapshot()
    assert exhausted['launches'] == initial['launch_limit']
    assert before['disposition']['action'] == Action.WAIT_AND_RESUME.value
    assert before['disposition']['reason'] == 'fault_scope_unconfirmed'
    assert 'disposition_resolution' not in before
    assert before['sequence'] == initial['launch_limit']
    assert all(a['status'] == 'settled' for a in exhausted['attempts'].values())
    calls = list(s.calls)
    for _ in range(2):
        with pytest.raises(RecoveryDeferred) as stopped:
            s.runner.reconcile()
        assert stopped.value.reason in {'execution_budget_exhausted', 'request_budget_exhausted'}
        state = s.recovery.snapshot()
        original = state['attempts'][attempt_id]
        assert {key: original[key] for key in before} == before
        assert effective_disposition(original)['action'] == Action.STOP_OR_DEFER.value
        assert effective_disposition(original)['reason'] == 'execution_budget_exhausted'
        assert state['launches'] == exhausted['launches']
        assert state['local_retries'] == exhausted['local_retries'] == 0
        assert state['plan'] == initial['plan'] and state['launch_limit'] == initial['launch_limit']
        report = summarize_recovery(state)
        assert 'execution_budget_exhausted' in report['stop_reasons']
        assert 'fault_scope_unconfirmed' not in report['pending_reasons']
        assert s.calls == calls
        rebuild(s)
