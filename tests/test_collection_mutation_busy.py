"""Only a closed, not-started BEGIN may retry its exact ledger mutation."""
import sqlite3
import time

import pytest

from tests.test_on_demand_accounts import pool_setup
from tests.test_collection_recovery_runner import setup, producer, SUCCESS
from tests.test_cleanup_renewal_isolation import independent_writer
from backend.audit_agent.collection_recovery_store import RecoveryBeginBusy, RecoveryCommitUnknown
from backend.audit_agent.collection_recovery_runner import RecoveryDeferred


def test_begin_proof_preserves_exact_token_payload_and_counter(setup):
    s = setup
    with independent_writer(s.recovery.db_path):
        with pytest.raises(RecoveryBeginBusy) as caught:
            s.recovery.record_busy_scan('original')
    error = caught.value
    assert error.phase == 'begin_not_started_closed'
    assert error.operation_token == 'original'
    assert error.payload_hash == s.recovery.fingerprint('busy_scan', {})
    assert s.recovery.snapshot()['busy_scans'] == 0
    assert error.retry()['busy_scans'] == 1
    assert error.retry()['replayed'] is True
    assert s.recovery.snapshot()['busy_scans'] == 1


@pytest.mark.parametrize('committed', [False, True])
def test_unknown_commit_receipt_never_retries_or_grants_launch(setup, monkeypatch, committed):
    s = setup
    calls = []
    def commit(db):
        calls.append(True)
        if committed:
            db.commit()
        raise sqlite3.OperationalError('lost commit acknowledgement')
    monkeypatch.setattr(s.recovery, '_commit', commit)
    if committed:
        result = s.runner._write(s.recovery.record_busy_scan, 'original')
        assert result['replayed'] and result['launch_allowed'] is False
    else:
        with pytest.raises(RecoveryDeferred) as caught:
            s.runner._write(s.recovery.record_busy_scan, 'original')
        assert caught.value.reason == 'database_commit_unknown'
    assert len(calls) == 1
    assert s.recovery.snapshot()['busy_scans'] == int(committed)


def test_begin_busy_close_failure_denies_retry_capability(setup, monkeypatch):
    s = setup
    connect = sqlite3.connect
    class Connection:
        def __init__(self, *args, **kwargs):
            self.db = connect(*args, **kwargs)
        def __getattr__(self, name):
            return getattr(self.db, name)
        def close(self):
            self.db.close()
            raise sqlite3.OperationalError('close unconfirmed')
    with independent_writer(s.recovery.db_path), monkeypatch.context() as patch:
        patch.setattr(sqlite3, 'connect', Connection)
        with pytest.raises(RecoveryCommitUnknown) as caught:
            s.recovery.record_busy_scan('original')
    assert caught.value.operation_token == 'original'
    assert not hasattr(caught.value, 'retry')
    assert s.recovery.snapshot()['busy_scans'] == 0


@pytest.mark.parametrize('delay', [.03, .3])
def test_independent_writer_release_resumes_same_read_after_technical_window(setup, delay):
    s = setup
    writer = independent_writer(s.recovery.db_path)
    writer.__enter__()
    released = False
    def sleep(seconds):
        nonlocal released
        if not released:
            time.sleep(delay)
            writer.__exit__(None, None, None)
            released = True
        else:
            time.sleep(seconds)
    s.runner.sleep = sleep
    try:
        result = s.runner.read('work', 'search', {}, producer(s, [SUCCESS]))
    finally:
        if not released:
            writer.__exit__(None, None, None)
    state = s.recovery.snapshot()
    assert result.contents == [{'id': 'one'}]
    assert len(s.calls) == state['launches'] == 1
    assert state['wait_used_ms'] >= int(delay * 1000)
    assert state['local_retries'] == state['busy_scans'] == 0
    used = state['wait_used_ms']
    s.runner.read('work', 'search', {}, producer(s, [SUCCESS]))
    assert s.recovery.snapshot()['wait_used_ms'] == used
    assert len(s.calls) == 1


@pytest.mark.parametrize('bound', ['deadline', 'cancel', 'budget'])
def test_prolonged_writer_is_bounded_without_producer(setup, bound):
    from backend.investigation_creation.errors import LeaseLostError
    s = setup
    s.runner.sleep = time.sleep
    if bound == 'deadline':
        s.health.deadline = time.monotonic() + .04
    elif bound == 'budget':
        s.recovery.wait('start', event='begin', now_ms=1000, reason='account_pool')
        s.recovery.wait('charge', event='end', now_ms=3600970, reason='account_pool')
    else:
        checks = []
        original = s.runner.check
        def check():
            original()
            checks.append(True)
            if len(checks) > 3:
                raise LeaseLostError('cancelled')
        s.runner.check = check
    start = time.monotonic()
    with independent_writer(s.recovery.db_path):
        with pytest.raises((RecoveryDeferred, LeaseLostError)) as caught:
            s.runner.read('work', 'search', {}, producer(s, [SUCCESS]))
    assert time.monotonic() - start < 2
    assert s.calls == []
    assert s.recovery.snapshot()['launches'] == 0
    if isinstance(caught.value, RecoveryDeferred):
        with pytest.raises(RecoveryDeferred):
            s.runner.wait_for_resume(caught.value.reason)


def test_busy_elapsed_credit_counts_once_with_active_wait(setup):
    s = setup
    s.recovery.wait('begin', event='begin', now_ms=1000, reason='account_pool')
    with independent_writer(s.recovery.db_path):
        with pytest.raises(RecoveryBeginBusy) as caught:
            s.recovery.wait('checkpoint-original', event='checkpoint', now_ms=1000, reason='account_pool')
    caught.value.retry(300)
    state = s.recovery.snapshot()
    assert state['wait_used_ms'] == 300 and not state['wait_clock_regressed']
    caught.value.retry(300)
    s.recovery.wait('next', event='checkpoint', now_ms=1300, reason='account_pool')
    assert s.recovery.snapshot()['wait_used_ms'] == 300
    s.recovery.wait('later', event='checkpoint', now_ms=1400, reason='account_pool')
    assert s.recovery.snapshot()['wait_used_ms'] == 400
    s.recovery.wait('regression', event='checkpoint', now_ms=1200, reason='account_pool')
    assert s.recovery.snapshot()['wait_clock_regressed']


def test_exhausted_retry_persists_receipt_without_original_mutation(setup):
    s = setup
    with independent_writer(s.recovery.db_path):
        with pytest.raises(RecoveryBeginBusy) as caught:
            s.recovery.record_busy_scan('original')
    result = caught.value.retry(3600000)
    assert result['busy_wait_exhausted'] and result['launch_allowed'] is False
    assert s.recovery.snapshot()['busy_scans'] == 0
    assert s.recovery.snapshot()['wait_used_ms'] == 3600000
    assert caught.value.retry(3600000)['replayed']
    with pytest.raises(RecoveryDeferred) as stopped:
        s.runner._write(s.recovery.record_busy_scan, 'original')
    assert stopped.value.reason == 'wait_budget_exhausted'


def test_prepare_busy_retries_only_original_mutation_and_keeps_launch_grant(setup, monkeypatch):
    s = setup
    original = s.recovery.prepare
    writer = independent_writer(s.recovery.db_path)
    calls = []
    released = False
    def prepare(token, **payload):
        calls.append((token, payload))
        writer.__enter__()
        return original(token, **payload)
    def sleep(seconds):
        nonlocal released
        if not released:
            time.sleep(.03)
            writer.__exit__(None, None, None)
            released = True
        else:
            time.sleep(seconds)
    monkeypatch.setattr(s.recovery, 'prepare', prepare)
    s.runner.sleep = sleep
    try:
        result = s.runner.read('work', 'search', {}, producer(s, [SUCCESS]))
    finally:
        if calls and not released:
            writer.__exit__(None, None, None)
    state = s.recovery.snapshot()
    assert result.contents == [{'id': 'one'}]
    assert len(calls) == len(s.calls) == state['launches'] == 1
    token, payload = calls[0]
    assert list(state['attempts']) == [token]
    receipt = s.recovery.receipt(token, s.recovery.fingerprint('prepare', {
        **payload, 'effect': payload['effect'].value}))
    assert receipt['launch_allowed'] is False and receipt['replayed']
    assert state['wait_used_ms'] >= 30


def test_busy_begin_keeps_original_time_without_double_charge(setup):
    s = setup
    with independent_writer(s.recovery.db_path):
        with pytest.raises(RecoveryBeginBusy) as caught:
            s.recovery.wait('original-begin', event='begin', now_ms=1000, reason='account_pool')
    caught.value.retry(300)
    state = s.recovery.snapshot()
    assert state['wait_used_ms'] == 300
    assert state['active_wait']['last_ms'] == 1000
    assert state['active_wait']['busy_credit_ms'] == 300
    s.recovery.wait('checkpoint', event='checkpoint', now_ms=1300, reason='account_pool')
    state = s.recovery.snapshot()
    assert state['wait_used_ms'] == 300 and not state['wait_clock_regressed']
    s.recovery.wait('end', event='end', now_ms=1400, reason='account_pool')
    assert s.recovery.snapshot()['wait_used_ms'] == 400


@pytest.mark.parametrize('event', ['end', 'checkpoint'])
@pytest.mark.parametrize('near_limit', [False, True])
def test_busy_wait_accounts_preexisting_elapsed_before_new_credit(setup, event, near_limit):
    s = setup
    if near_limit:
        s.recovery.wait('earlier-begin', event='begin', now_ms=0, reason='account_pool')
        s.recovery.wait('earlier-end', event='end', now_ms=3599550, reason='account_pool')
        start = 3599550
    else:
        start = 1000
    before = s.recovery.snapshot()['wait_used_ms']
    s.recovery.wait('begin', event='begin', now_ms=start, reason='account_pool')
    s.clock[0] = start + 200
    writer = independent_writer(s.recovery.db_path)
    writer.__enter__()
    released = False
    def sleep(seconds):
        nonlocal released
        if not released:
            time.sleep(.3)
            s.clock[0] = start + 500
            writer.__exit__(None, None, None)
            released = True
        else:
            time.sleep(seconds)
    s.runner.sleep = sleep
    try:
        if near_limit:
            with pytest.raises(RecoveryDeferred) as stopped:
                s.runner._write(s.recovery.wait, 'original-wait', event=event,
                                now_ms=start + 200, reason='account_pool')
            assert stopped.value.reason == 'database_mutation_wait_exhausted'
        else:
            result = s.runner._write(s.recovery.wait, 'original-wait', event=event,
                                     now_ms=start + 200, reason='account_pool')
    finally:
        if not released:
            writer.__exit__(None, None, None)
    if near_limit:
        state = s.recovery.snapshot()
        assert state['wait_used_ms'] == before
        assert state['active_wait']['last_ms'] == start
        assert s.recovery.receipt('original-wait', s.recovery.fingerprint('wait',
            dict(event=event, now_ms=start + 200, reason='account_pool'))) is None
        with pytest.raises(RecoveryDeferred) as exhausted:
            s.runner.wait_for_resume(stopped.value.reason)
        assert exhausted.value.reason == 'database_mutation_wait_exhausted'
        assert state['launches'] == 0 and s.calls == []
        return
    state = s.recovery.snapshot()
    assert state['wait_used_ms'] >= min(3600000, before + 500)
    assert state['wait_used_ms'] == result['waited_ms']
    assert result['deferred'] is near_limit
    assert state['launches'] == 0 and s.calls == []
    used = state['wait_used_ms']
    replay = s.runner._write(s.recovery.wait, 'original-wait', event=event,
                            now_ms=start + 200, reason='account_pool')
    assert replay['replayed'] and s.recovery.snapshot()['wait_used_ms'] == used
    if event == 'checkpoint':
        s.recovery.wait('next', event='checkpoint', now_ms=start + 500, reason='account_pool')
        assert s.recovery.snapshot()['wait_used_ms'] == used
    else:
        assert state['active_wait'] is None


def test_wait_end_exhaustion_prevents_new_prepare_after_active_wait_cleared(setup):
    s = setup
    s.recovery.wait('earlier-begin', event='begin', now_ms=0, reason='account_pool')
    s.recovery.wait('earlier-end', event='end', now_ms=3599550, reason='account_pool')
    s.recovery.wait('begin', event='begin', now_ms=3599550, reason='account_pool')
    with independent_writer(s.recovery.db_path):
        with pytest.raises(RecoveryBeginBusy) as caught:
            s.recovery.wait('original-end', event='end', now_ms=3599750, reason='account_pool')
    result = caught.value.retry(300)
    assert result['deferred'] and result['waited_ms'] == 3600000
    assert s.recovery.snapshot()['active_wait'] is None
    s.clock[0] = 3600050
    with pytest.raises(RecoveryDeferred) as stopped:
        s.runner.read('work', 'search', {}, producer(s, [SUCCESS]))
    assert stopped.value.reason == 'wait_budget_exhausted'
    with pytest.raises(RecoveryDeferred) as waiting:
        s.runner.wait_for_resume(stopped.value.reason)
    assert waiting.value.reason == 'wait_budget_exhausted'
    assert s.recovery.snapshot()['launches'] == 0 and s.calls == []


def test_each_busy_original_receipt_replay_charges_its_physical_wait(setup):
    s = setup
    s.runner._write(s.recovery.bind_work, 'original', work_id='work', descriptor={})
    used = 0
    for delay in (.3, .03):
        writer = independent_writer(s.recovery.db_path)
        writer.__enter__()
        released = False
        def sleep(seconds):
            nonlocal released
            if not released:
                time.sleep(delay)
                writer.__exit__(None, None, None)
                released = True
            else:
                time.sleep(seconds)
        s.runner.sleep = sleep
        try:
            result = s.runner._write(s.recovery.bind_work, 'original', work_id='work', descriptor={})
        finally:
            if not released:
                writer.__exit__(None, None, None)
        assert result['replayed'] and result['launch_allowed'] is False
        state = s.recovery.snapshot()
        assert state['wait_used_ms'] >= used + int(delay * 1000)
        used = state['wait_used_ms']
    assert len(state['works']) == 1 and state['launches'] == 0


def test_busy_event_identity_survives_repeated_begin_and_charges_once(setup):
    s = setup
    s.recovery.record_busy_scan('original')
    with independent_writer(s.recovery.db_path):
        with pytest.raises(RecoveryBeginBusy) as first:
            s.recovery.record_busy_scan('original')
        with pytest.raises(RecoveryBeginBusy) as second:
            first.value.retry(100)
    assert first.value.busy_event_token == second.value.busy_event_token
    assert second.value.retry(300)['replayed']
    assert second.value.retry(300)['replayed']
    assert s.recovery.snapshot()['wait_used_ms'] == 300
    assert s.recovery.snapshot()['busy_scans'] == 1
    with independent_writer(s.recovery.db_path):
        with pytest.raises(RecoveryBeginBusy) as third:
            s.recovery.record_busy_scan('original')
    assert third.value.busy_event_token != first.value.busy_event_token
    third.value.retry(200)
    assert s.recovery.snapshot()['wait_used_ms'] == 500
    assert s.recovery.snapshot()['busy_scans'] == 1


@pytest.mark.parametrize('committed', [False, True])
def test_busy_replay_unknown_commit_queries_new_wait_event_not_old_receipt(setup, monkeypatch, committed):
    s = setup
    s.recovery.record_busy_scan('original')
    with independent_writer(s.recovery.db_path):
        with pytest.raises(RecoveryBeginBusy) as caught:
            s.recovery.record_busy_scan('original')
    commits = []
    def commit(db):
        commits.append(True)
        if committed:
            db.commit()
        raise sqlite3.OperationalError('unknown busy accounting commit')
    monkeypatch.setattr(s.recovery, '_commit', commit)
    if committed:
        result = s.runner._write(caught.value.retry, 300)
        assert result['replayed'] and result['launch_allowed'] is False
    else:
        with pytest.raises(RecoveryDeferred) as stopped:
            s.runner._write(caught.value.retry, 300)
        assert stopped.value.reason == 'database_commit_unknown'
    assert commits == [True]
    assert s.recovery.snapshot()['wait_used_ms'] == (300 if committed else 0)
    assert s.recovery.snapshot()['busy_scans'] == 1
    from backend.audit_agent.collection_busy_intent import make_intent
    event_hash = s.recovery.fingerprint('busy_wait', make_intent(s.recovery.run_id,
        s.recovery.claim_token, 'original', s.recovery.fingerprint('busy_scan', {}),
        caught.value.busy_event_token, 3600000))
    assert bool(s.recovery.receipt(caught.value.busy_event_token, event_hash)) is committed


def test_busy_replay_close_unknown_preserves_new_wait_receipt_identity(setup, monkeypatch):
    s = setup
    s.recovery.record_busy_scan('original')
    with independent_writer(s.recovery.db_path):
        with pytest.raises(RecoveryBeginBusy) as busy:
            s.recovery.record_busy_scan('original')
    connect = sqlite3.connect
    class Connection:
        def __init__(self, *args, **kwargs):
            self.db = connect(*args, **kwargs)
        def __getattr__(self, name):
            return getattr(self.db, name)
        def close(self):
            self.db.close()
            raise sqlite3.OperationalError('close acknowledgement unknown')
    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, 'connect', Connection)
        with pytest.raises(RecoveryCommitUnknown) as uncertain:
            busy.value.retry(300)
    assert uncertain.value.operation_token == busy.value.busy_event_token
    result = s.recovery.receipt(uncertain.value.operation_token, uncertain.value.payload_hash)
    assert result['replayed'] and result['launch_allowed'] is False
    assert s.recovery.snapshot()['wait_used_ms'] == 300
    assert s.recovery.snapshot()['busy_scans'] == 1
