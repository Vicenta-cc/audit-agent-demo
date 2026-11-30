"""Analysis authority reads reuse collection waits, without replaying business work."""
import sqlite3

import pytest

from tests.test_on_demand_accounts import pool_setup
from tests.test_collection_recovery_runner import setup
from tests.test_collection_local_wait_runner import local, local_freeze
from backend.audit_agent.pipeline import AuditPipeline
from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
from backend.investigation_creation.errors import LeaseLostError
from backend.task_admission.store import AdmissionError


def pipeline(s):
    value = AuditPipeline.__new__(AuditPipeline)
    value.job_id = 'job'
    value._ordinary_recovery_enabled = True
    value._admission_execution = (s.admission, 'run', 'claim')
    value._collection_recovery_runner = s.runner
    return value


@pytest.mark.parametrize('after', ['available', 'cancelled', 'lost'])
def test_closed_admission_busy_rechecks_original_authority(local, monkeypatch, after):
    s = local
    subject = pipeline(s)
    wait = s.runner.local_wait
    with sqlite3.connect(s.admission.db_path, timeout=0) as lock:
        lock.execute('BEGIN EXCLUSIVE')
        calls = []
        def release(seconds):
            calls.append(seconds)
            if after == 'cancelled':
                lock.execute("UPDATE task_admissions SET decision='CANCELLED' WHERE task_id='run'")
            lock.commit()
            if after == 'lost':
                def lost():
                    raise LeaseLostError('offline lost claim')
                monkeypatch.setattr(s.health, 'check', lost)
        monkeypatch.setattr(wait, '_sleep', release)
        if after == 'available':
            result = subject._assert_collection_execution()
            assert result['task_id'] == 'run' and result['execution_token'] == 'claim'
        else:
            with pytest.raises(AdmissionError if after == 'cancelled' else LeaseLostError):
                subject._assert_collection_execution()
    assert calls and subject._collection_recovery_runner.local_wait is wait
    assert s.calls == [] and s.recovery._snapshot()['launches'] == 0


def test_persistent_authority_busy_exhausts_shared_wait_without_new_allowance(local):
    s = local
    subject = pipeline(s)
    wait = s.runner.local_wait
    wait.limit_ms = 50
    with sqlite3.connect(s.admission.db_path, timeout=0) as lock:
        lock.execute('BEGIN EXCLUSIVE')
        with pytest.raises(RecoveryDeferred) as error:
            subject._assert_collection_execution()
        assert error.value.reason == 'wait_budget_exhausted'
        assert error.value.recovery_runner is s.runner
        # The initial read's own technical timeout is separate; the bounded
        # retry span must use this same controller, not allocate another one.
        assert wait.remaining_ms == 0
        lock.rollback()
    with pytest.raises(RecoveryDeferred):
        subject._assert_collection_execution()
    assert s.calls == [] and s.recovery._snapshot()['launches'] == 0


@pytest.mark.parametrize('mode', ['before_runner', 'io_error'])
def test_unhandled_authority_error_is_not_retried(local, monkeypatch, mode):
    import backend.task_admission.execution as execution
    s = local
    subject = pipeline(s)
    error = sqlite3.OperationalError('offline nonrecoverable read')
    error.sqlite_errorcode = sqlite3.SQLITE_IOERR if mode == 'io_error' else sqlite3.SQLITE_BUSY
    if mode == 'before_runner':
        subject._collection_recovery_runner = None
    calls = []
    def failed(*args):
        calls.append(True)
        raise error
    monkeypatch.setattr(execution, 'assert_collection_task', failed)
    with pytest.raises(sqlite3.OperationalError) as caught:
        subject._assert_collection_execution()
    assert caught.value is error and len(calls) == 1
    assert s.calls == []
