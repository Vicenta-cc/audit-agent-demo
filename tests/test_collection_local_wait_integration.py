"""New-policy integration: real locks/fences/ledger, offline producer only."""
import os
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from tests.test_on_demand_accounts import pool_setup, busy
from tests.test_collection_recovery_runner import setup
from tests.test_crawler_authority_browser_busy import pinned
from tests.test_camoufox_direct_route import direct
from backend.audit_agent.collection_recovery_store import CollectionRecoveryStore
from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
from backend.audit_agent.collection_wait import CollectionWaitController
from backend.audit_agent.on_demand_accounts import AccountWaitDeferred
from backend.investigation_creation.errors import LeaseLostError
from backend.task_admission.store import AdmissionError


@pytest.fixture(autouse=True)
def new_policy(monkeypatch):
    original = CollectionRecoveryStore.freeze
    def freeze(self, token, plan, **kwargs):
        return original(self, token, plan, wait_policy='claim_local_v1')
    monkeypatch.setattr(CollectionRecoveryStore, 'freeze', freeze)


@pytest.fixture
def local(setup):
    s = setup
    s.now = [time.monotonic()]
    s.sleep_hook = lambda: None
    def sleep(seconds):
        s.now[0] += seconds
        s.sleep_hook()
    controller = CollectionWaitController(s.health, s.recovery.db_path, 'run', 'claim',
        limit_ms=250, monotonic=lambda: s.now[0], sleep=sleep)
    s.health.collection_wait_controller = controller
    s.runner.activate_wait_policy('claim_local_v1')
    s.pool.poll_seconds = .05
    s.pool.ledger_write = s.runner._write
    s.pool.wait_event = s.runner.wait_event
    s.pool.wait_active = s.runner.wait_active
    s.pool.wait_pause = s.runner.wait_pause
    s.pool.retry_check = s.runner.retry_check
    s.wait = controller
    assert s.recovery.snapshot()['wait_policy'] == 'claim_local_v1'
    return s


def test_local_persistent_real_account_locks_end_without_read_or_db_wait_polling(local, monkeypatch):
    s = local
    monkeypatch.setattr(s.recovery, 'wait', lambda *a, **kw: pytest.fail('local wait wrote legacy ledger'))
    with busy(*s.ids), pytest.raises((RecoveryDeferred, AccountWaitDeferred)) as stopped:
        with s.pool.claim('blocked'):
            pytest.fail('locked account was reused')
    assert stopped.value.reason == 'wait_budget_exhausted'
    assert s.wait.used_ms == 250
    assert s.recovery._snapshot()['launches'] == 0
    assert s.recovery._snapshot()['wait_used_ms'] == 0
    assert not s.route_checks


@pytest.mark.parametrize('change', ['cancel', 'replace'])
def test_local_wait_observes_independent_process_cancel_or_claim_replacement(local, change):
    s = local
    fired = []
    def control():
        if fired:
            return
        fired.append(True)
        sql = ("UPDATE task_admissions SET decision='CANCELLED'" if change == 'cancel'
               else "UPDATE investigation_runs SET claim_token='replacement'")
        subprocess.run([sys.executable, '-c',
            'import sqlite3,sys; d=sqlite3.connect(sys.argv[1]); d.execute(sys.argv[2]); d.commit(); d.close()',
            str(s.recovery.db_path), sql], check=True, timeout=5)
    s.sleep_hook = control
    with busy(*s.ids), pytest.raises((AdmissionError, LeaseLostError)):
        with s.pool.claim('cancel-or-loss'):
            pytest.fail('stale claim acquired an account')
    assert fired and s.wait.used_ms < 250
    assert not s.route_checks
    assert all(not s.accounts.pending_account_operations(ident) for ident in s.ids)


def test_local_real_account_release_preserves_wait_and_ends_before_collection(local):
    s = local
    with busy(*s.ids) as release:
        s.sleep_hook = release
        with s.pool.claim('released') as claimed:
            assert 0 < s.wait.used_ms < 250
            assert not s.wait.active
            prior = s.wait.used_ms
            s.now[0] += 100
            assert s.wait.used_ms == prior
            claimed.operation.confirm_success()
    assert s.recovery.snapshot()['wait_used_ms'] == 0


def test_local_unknown_producer_result_retains_old_attempt_and_account_pending(local):
    from tests.test_collection_recovery_runner import test_unknown_receipt_preserves_pending_and_never_replays
    test_unknown_receipt_preserves_pending_and_never_replays(local)
    state = local.recovery.snapshot()
    assert state['wait_policy'] == 'claim_local_v1'
    assert state['launches'] == 1
    assert len(local.calls) == 1


def test_local_unknown_commit_retains_token_across_runner_rebuild(local, monkeypatch):
    from backend.audit_agent.collection_recovery_runner import CollectionRecoveryRunner
    s = local
    original = s.recovery._commit
    monkeypatch.setattr(s.recovery, '_commit', lambda db: (_ for _ in ()).throw(RuntimeError('unknown')))
    with pytest.raises(RecoveryDeferred):
        s.runner._write(s.recovery.record_busy_scan, 'unproved')
    monkeypatch.setattr(s.recovery, '_commit', original)
    runner = CollectionRecoveryRunner(s.pool, s.recovery, s.health, s.runner.root,
        s.route, s.health.checkpoint, wait_policy='claim_local_v1')
    assert runner.local_wait is s.wait
    for call in (lambda: runner.read('new', 'search', {}, lambda *a: pytest.fail('unknown cannot launch')),
                 lambda: runner.completed_reads('search')):
        with pytest.raises(RecoveryDeferred):
            call()
    assert s.recovery.snapshot()['launches'] == 0


def test_local_process_crash_releases_fd_but_pending_operation_blocks_reuse(local):
    s = local
    pid = os.fork()
    if pid == 0:
        try:
            with s.pool.claim('crash-with-pending'):
                os._exit(0)
        except BaseException:
            os._exit(2)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        done, status = os.waitpid(pid, os.WNOHANG)
        if done:
            break
        time.sleep(.01)
    else:
        os.kill(pid, 15)
        os.waitpid(pid, 0)
        pytest.fail('test-owned child did not reach crash boundary')
    assert os.waitstatus_to_exitcode(status) == 0
    assert any(s.accounts.pending_account_operations(ident) for ident in s.ids)
    # The OS flock is gone, but losing the process is not evidence that its
    # operation ended safely. No replacement account READ may start.
    with busy(*s.ids):
        pass
    with pytest.raises((RecoveryDeferred, AccountWaitDeferred)):
        s.runner.read('after-crash', 'search', {}, lambda *a: pytest.fail('pending operation replay'))
    assert s.recovery.snapshot()['launches'] == 0


def test_local_auth_grants_and_exit_checks_remain_mandatory(local, monkeypatch):
    from tests.test_on_demand_accounts import test_revoked_primary_does_not_revoke_task_or_authorize_other_users_account
    from tests.test_on_demand_accounts import test_changed_exit_is_not_bypassed_by_next_account
    test_revoked_primary_does_not_revoke_task_or_authorize_other_users_account(local)
    local.route_checks.clear()
    test_changed_exit_is_not_bypassed_by_next_account(local, monkeypatch)


def test_route_renewal_keeps_same_authority_while_local_wait_active(pinned, monkeypatch, tmp_path):
    from tests.test_authority_continuity import test_independent_writer_recovers_same_route_without_restarting
    _, _, owner = pinned
    health = SimpleNamespace(check=lambda: None, checkpoint_once=lambda **kw: None, deadline=time.monotonic()+60,
        run_id='run', claim_token='claim', store=SimpleNamespace(db_path=tmp_path/'control.db'))
    controller = CollectionWaitController(health, health.store.db_path, 'run', 'claim')
    health.collection_wait_controller = controller
    owner.execution_health = health
    controller.event('begin', 'account_pool')
    test_independent_writer_recovers_same_route_without_restarting(pinned, monkeypatch, 3)
    assert controller.active and controller.used_ms >= 2500
    controller.event('end', 'account_pool')
    assert not controller.active
