"""Durable BUSY accounting; private SQLite/files and real process death only."""
import json
import os
from pathlib import Path
import selectors
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from tests.test_on_demand_accounts import pool_setup
from tests.test_collection_recovery_runner import setup, producer, SUCCESS
from tests.test_cleanup_renewal_isolation import independent_writer
from backend.audit_agent.collection_busy_intent import BusyIntentJournal, make_intent
from backend.audit_agent.collection_recovery_store import CollectionRecoveryStore, RecoveryBeginBusy
from backend.audit_agent.collection_recovery_runner import CollectionRecoveryRunner, RecoveryDeferred
from backend.investigation_creation.errors import LeaseLostError


def intent_for(s, proof, bound=1000):
    return make_intent(s.recovery.run_id, s.recovery.claim_token, proof.operation_token,
                       proof.payload_hash, proof.busy_event_token, bound)


def test_intent_is_durable_before_any_blocking_check(setup):
    s = setup
    checks = []
    def check():
        intents = s.runner.busy_intents.read_all()
        assert len(intents) == 1
        assert intents[0]['operation_token'] == 'original'
        checks.append(True)
        raise LeaseLostError('stop after evidence')
    s.runner.check = check
    with independent_writer(s.recovery.db_path):
        with pytest.raises(LeaseLostError):
            s.runner._write(s.recovery.record_busy_scan, 'original')
    assert checks == [True]
    assert s.recovery.snapshot()['busy_scans'] == 0


def test_two_real_killed_processes_charge_each_intent_once_under_new_claim(setup):
    s = setup
    code = r'''
import sys,time
from types import SimpleNamespace
from backend.audit_agent.collection_recovery_store import CollectionRecoveryStore
from backend.audit_agent.collection_recovery_runner import CollectionRecoveryRunner
store=CollectionRecoveryStore(sys.argv[1],'run',sys.argv[3],local_health_check=lambda:None)
def blocked():
 print('DURABLE_INTENT',flush=True)
 sys.stdin.readline()
runner=CollectionRecoveryRunner(None,store,SimpleNamespace(deadline=time.monotonic()+10),
 sys.argv[2],None,blocked)
runner._write(store.record_busy_scan,sys.argv[4])
'''
    original_tokens = []
    for index in range(2):
        claim = 'crash-claim-' + str(index)
        token = 'never-replay-' + str(index)
        original_tokens.append(token)
        with sqlite3.connect(s.recovery.db_path) as db:
            db.execute("UPDATE investigation_runs SET claim_token=?", (claim,))
        with independent_writer(s.recovery.db_path):
            child = subprocess.Popen([sys.executable, '-c', code, str(s.recovery.db_path),
                str(s.runner.root), claim, token], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True)
            try:
                with selectors.DefaultSelector() as ready:
                    ready.register(child.stdout, selectors.EVENT_READ)
                    assert ready.select(5), 'child did not durably publish its intent'
                assert child.stdout.readline().strip() == 'DURABLE_INTENT'
                assert len(s.runner.busy_intents.read_all()) == index + 1
                child.kill()
                child.wait(timeout=5)
                assert child.returncode < 0
            finally:
                if child.poll() is None:
                    child.kill()
                child.communicate(timeout=5)
    with sqlite3.connect(s.recovery.db_path) as db:
        db.execute("UPDATE investigation_runs SET claim_token='recovered-claim'")
    recovery = CollectionRecoveryStore(s.recovery.db_path, 'run', 'recovered-claim',
                                       local_health_check=lambda: None)
    expected = sum(i['upper_bound_ms'] for i in s.runner.busy_intents.read_all())
    assert 15000 < expected <= 20000
    for _ in range(2):
        rebuilt = CollectionRecoveryRunner(None, recovery,
            SimpleNamespace(deadline=time.monotonic()+30), s.runner.root, None, lambda:None)
        rebuilt._reconcile_busy_intents()
        state = recovery.snapshot()
        assert state['wait_used_ms'] == expected
        assert state['busy_scans'] == state['launches'] == 0
        assert state['active_wait'] is None
    for token in original_tokens:
        assert recovery.receipt(token, recovery.fingerprint('busy_scan', {})) is None


def test_conservative_recovery_never_grants_old_same_claim_stack_authority(setup):
    s = setup
    with independent_writer(s.recovery.db_path):
        with pytest.raises(RecoveryBeginBusy) as caught:
            s.recovery.record_busy_scan('original')
    intent = intent_for(s, caught.value)
    s.runner.busy_intents.persist(intent)
    s.recovery.wait('wait', event='begin', now_ms=1000, reason='account_pool')
    s.runner._reconcile_busy_intents()
    state = s.recovery.snapshot()
    assert state['wait_used_ms'] == 1000
    assert 'busy_credit_ms' not in state['active_wait']
    with pytest.raises(RecoveryDeferred) as stopped:
        s.runner._write(caught.value.retry, 20, intent)
    assert stopped.value.reason == 'busy_original_mutation_not_resumed'
    assert s.recovery.snapshot()['busy_scans'] == 0
    assert s.recovery.snapshot()['wait_used_ms'] == 1000


def test_late_original_claim_cannot_commit_after_takeover(setup):
    s = setup
    with independent_writer(s.recovery.db_path):
        with pytest.raises(RecoveryBeginBusy) as caught:
            s.recovery.record_busy_scan('original')
    intent = intent_for(s, caught.value)
    s.runner.busy_intents.persist(intent)
    with sqlite3.connect(s.recovery.db_path) as db:
        db.execute("UPDATE investigation_runs SET claim_token='replacement'")
    with pytest.raises(LeaseLostError):
        caught.value.retry(20, intent)
    assert s.recovery.snapshot()['busy_scans'] == 0


@pytest.mark.parametrize('corruption', ['partial', 'malformed', 'wrong_run', 'symlink'])
def test_invalid_intent_blocks_new_read_before_producer(setup, corruption):
    s = setup
    directory = s.runner.root / 'busy-intents'
    directory.mkdir(mode=0o700)
    path = directory / ('busy-wait:' + 'a'*32 + '.json')
    if corruption == 'partial':
        (directory / '.pending-partial').write_text('{')
    elif corruption == 'malformed':
        path.write_text('{')
    elif corruption == 'symlink':
        target = s.runner.root / 'outside'
        target.write_text('{}')
        path.symlink_to(target)
    else:
        path.write_text(json.dumps(make_intent('other-run', 'claim', 'original', 'a'*64,
                                             'busy-wait:'+'a'*32, 1000)))
    with pytest.raises(RecoveryDeferred) as caught:
        s.runner.read('work', 'search', {}, producer(s, [SUCCESS]))
    assert caught.value.reason == 'busy_intent_unconfirmed'
    assert s.calls == [] and s.recovery.snapshot()['launches'] == 0


def test_failed_fsync_leaves_evidence_and_blocks_future_read(setup, monkeypatch):
    s = setup
    original = os.fsync
    calls = []
    def fsync(fd):
        calls.append(True)
        if len(calls) == 2:
            raise OSError('private filesystem sync unavailable')
        return original(fd)
    with independent_writer(s.recovery.db_path), monkeypatch.context() as patch:
        patch.setattr(os, 'fsync', fsync)
        with pytest.raises(RecoveryDeferred) as stopped:
            s.runner._write(s.recovery.record_busy_scan, 'original')
    assert stopped.value.reason == 'busy_intent_unconfirmed'
    with pytest.raises(RecoveryDeferred):
        s.runner.read('work', 'search', {}, producer(s, [SUCCESS]))
    assert s.calls == []


@pytest.mark.parametrize('committed', [False, True])
def test_unknown_accounting_commit_recovers_only_exact_durable_event(setup, monkeypatch, committed):
    s = setup
    writer = independent_writer(s.recovery.db_path)
    writer.__enter__()
    released = False
    def sleep(seconds):
        nonlocal released
        if not released:
            time.sleep(.03)
            writer.__exit__(None, None, None)
            released = True
    s.runner.sleep = sleep
    original = s.recovery._commit
    def commit(db):
        if committed:
            db.commit()
        raise sqlite3.OperationalError('lost acknowledgement')
    monkeypatch.setattr(s.recovery, '_commit', commit)
    try:
        if committed:
            result = s.runner._write(s.recovery.record_busy_scan, 'original')
            assert result['launch_allowed'] is False
        else:
            with pytest.raises(RecoveryDeferred) as stopped:
                s.runner._write(s.recovery.record_busy_scan, 'original')
            assert stopped.value.reason == 'database_commit_unknown'
    finally:
        if not released:
            writer.__exit__(None, None, None)
    monkeypatch.setattr(s.recovery, '_commit', original)
    intent, = s.runner.busy_intents.read_all()
    before = s.recovery.snapshot()['wait_used_ms']
    for _ in range(2):
        s.runner._reconcile_busy_intents()
        state = s.recovery.snapshot()
        assert state['wait_used_ms'] == (before if committed else intent['upper_bound_ms'])
        assert state['busy_scans'] == int(committed)
        assert state['launches'] == 0


def test_crash_during_intent_reconciliation_records_secondary_wait_once(setup):
    s = setup
    with independent_writer(s.recovery.db_path):
        with pytest.raises(RecoveryBeginBusy) as original:
            s.recovery.record_busy_scan('original-business')
    primary = intent_for(s, original.value, bound=1000)
    s.runner.busy_intents.persist(primary)
    code = r'''
import sys,time
from types import SimpleNamespace
from backend.audit_agent.collection_recovery_store import CollectionRecoveryStore
from backend.audit_agent.collection_recovery_runner import CollectionRecoveryRunner
store=CollectionRecoveryStore(sys.argv[1],'run','claim',local_health_check=lambda:None)
def blocked():
 if len(runner.busy_intents.read_all()) == 2:
  print('SECONDARY_DURABLE',flush=True)
  sys.stdin.readline()
runner=CollectionRecoveryRunner(None,store,SimpleNamespace(deadline=time.monotonic()+10),
 sys.argv[2],None,blocked)
runner._reconcile_busy_intents()
'''
    with independent_writer(s.recovery.db_path):
        child = subprocess.Popen([sys.executable, '-c', code, str(s.recovery.db_path),
            str(s.runner.root)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)
        try:
            with selectors.DefaultSelector() as ready:
                ready.register(child.stdout, selectors.EVENT_READ)
                assert ready.select(5)
            assert child.stdout.readline().strip() == 'SECONDARY_DURABLE'
            child.kill()
            child.wait(timeout=5)
        finally:
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=5)
    with sqlite3.connect(s.recovery.db_path) as db:
        db.execute("UPDATE investigation_runs SET claim_token='takeover'")
    recovery = CollectionRecoveryStore(s.recovery.db_path, 'run', 'takeover', local_health_check=lambda:None)
    intents = s.runner.busy_intents.read_all()
    assert len(intents) == 2
    expected = sum(i['upper_bound_ms'] for i in intents)
    secondary, = [i for i in intents if i['event_token'] != primary['event_token']]
    assert secondary['operation_token'] == primary['event_token']
    for _ in range(2):
        runner = CollectionRecoveryRunner(None, recovery,
            SimpleNamespace(deadline=time.monotonic()+30), s.runner.root, None, lambda:None)
        runner._reconcile_busy_intents()
        state = recovery.snapshot()
        assert state['wait_used_ms'] == expected
        assert state['busy_scans'] == state['launches'] == 0
        assert recovery.receipt('original-business', recovery.fingerprint('busy_scan', {})) is None
