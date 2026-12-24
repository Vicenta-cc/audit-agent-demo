"""Offline transport recovery uses the existing ledger, pool and retry budget."""
import pytest
from tests.test_on_demand_accounts import pool_setup
from tests.test_collection_recovery_runner import setup, producer, SUCCESS
from backend.audit_agent.collection_recovery_runner import RecoveryDeferred

NETWORK = ('network', 'shared', 'search', 'PROXY_TRANSPORT_FAILED')


def resume(s):
    s.runner.probe_shared = lambda key: 'offline-trusted-probe-' + str(s.recovery.snapshot()['launches'])
    s.runner.reconcile()


def test_network_shared_requires_probe_then_same_account_retry(setup):
    s = setup
    read = producer(s, [NETWORK, SUCCESS])
    with pytest.raises(RecoveryDeferred):
        s.runner.read('w', 'search', {}, read)
    old = s.recovery.snapshot()
    first_id, first = next(iter(old['attempts'].items()))
    assert old['launches'] == 1 and old['local_retries'] == 0
    resume(s)
    result = s.runner.read('w', 'search', {}, read)
    assert result.contents == [{'id': 'one'}]
    assert s.calls[0] == s.calls[1]
    now = s.recovery.snapshot()
    assert now['launches'] == 2 and now['local_retries'] == 1
    assert now['attempts'][first_id]['disposition'] == first['disposition']
    assert now['attempts'][first_id]['disposition_resolution']['reason'] == 'transport_read_reconciled'
    s.runner.reconcile()
    assert s.runner.read('w', 'search', {}, read).contents == result.contents
    assert s.recovery.snapshot()['launches'] == 2 and len(s.calls) == 2


def test_network_a_a_b_b_c_with_cumulative_budget(setup):
    s = setup
    read = producer(s, [NETWORK] * 4 + [SUCCESS])
    for i in range(4):
        with pytest.raises(RecoveryDeferred):
            s.runner.read('w', 'search', {}, read)
        assert len(s.calls) == i + 1
        resume(s)
    result = s.runner.read('w', 'search', {}, read)
    assert result.contents
    assert s.calls[0] == s.calls[1] and s.calls[2] == s.calls[3]
    assert len(set(s.calls)) == 3
    state = s.recovery.snapshot()
    assert state['launches'] == 5 and state['local_retries'] == 2
    assert not state['shared_cooldowns']


def test_stale_probe_does_not_clear_new_same_code_failure(setup):
    s = setup
    read = producer(s, [NETWORK] * 3)
    with pytest.raises(RecoveryDeferred):
        s.runner.read('w', 'search', {}, read)
    resume(s)
    s.runner.probe_shared = None
    with pytest.raises(RecoveryDeferred):
        s.runner.read('w', 'search', {}, read)
    state = s.recovery.snapshot()
    assert state['shared_cooldowns'] and len(s.calls) == 2
    with pytest.raises(RecoveryDeferred):
        s.runner.reconcile()
    assert len(s.calls) == 2 and state['local_retries'] == 1


def test_network_wait_new_claim_keeps_old_identity_and_budget(setup):
    from types import SimpleNamespace
    import sqlite3
    from backend.audit_agent.collection_recovery_runner import CollectionRecoveryRunner
    from backend.audit_agent.collection_recovery_store import CollectionRecoveryStore
    s = setup
    read = producer(s, [NETWORK, NETWORK, SUCCESS])
    with pytest.raises(RecoveryDeferred):
        s.runner.read('w', 'search', {}, read)
    resume(s)
    with pytest.raises(RecoveryDeferred):
        s.runner.read('w', 'search', {}, read)
    before = s.recovery.snapshot()
    with s.admission.connect() as db:
        db.execute("UPDATE investigation_runs SET claim_token='replacement' WHERE id='run'")
        db.execute("UPDATE task_admissions SET execution_token='replacement' WHERE task_id='run'")
    def check():
        with sqlite3.connect(s.recovery.db_path) as db:
            assert db.execute("SELECT 1 FROM investigation_runs WHERE id='run' AND claim_token='replacement' AND status='RUNNING'").fetchone()
    s.health = SimpleNamespace(run_id='run', claim_token='replacement', store=s.health.store,
                              deadline=s.health.deadline, check=check, checkpoint=check)
    s.recovery = CollectionRecoveryStore(s.recovery.db_path, 'run', 'replacement', local_health_check=check)
    s.pool.recovery, s.pool.health = s.recovery, s.health
    s.pool.execution = (s.admission, 'run', 'replacement')
    s.runner = CollectionRecoveryRunner(s.pool, s.recovery, s.health, s.runner.root, s.route, check,
        clock_ms=lambda: s.clock[0], sleep=s.pool.sleep)
    resume(s)
    assert s.runner.read('w', 'search', {}, read).contents
    assert s.calls[0] == s.calls[1] and s.calls[2] != s.calls[0]
    state = s.recovery.snapshot()
    assert state['local_retries'] == before['local_retries'] == 1
    assert state['launches'] == 3
    for key, attempt in before['attempts'].items():
        assert state['attempts'][key]['creating_claim'] == attempt['creating_claim'] == 'claim'
        assert state['attempts'][key]['account_id'] == attempt['account_id']


@pytest.mark.parametrize('failure', ['busy', 'pending', 'cancel', 'unknown'])
def test_production_probe_does_not_launch_after_failed_checks(setup, monkeypatch, failure):
    import sqlite3
    from backend.audit_agent import crawler_route
    s = setup
    read = producer(s, [NETWORK, SUCCESS])
    with pytest.raises(RecoveryDeferred):
        s.runner.read('w', 'search', {}, read)
    def probe(*args, **kwargs):
        if failure == 'busy':
            error = sqlite3.OperationalError('offline busy')
            error.sqlite_errorcode = sqlite3.SQLITE_BUSY
            raise error
        if failure == 'pending':
            from backend.audit_agent.account_operation_store import AccountOperationPending
            raise AccountOperationPending()
        raise RuntimeError(failure)
    monkeypatch.setattr(crawler_route, 'recover_collection_transport', probe)
    s.runner.probe_shared = s.runner.probe_shared_transport
    with pytest.raises(RecoveryDeferred if failure in {'busy', 'pending'} else RuntimeError):
        s.runner.reconcile()
    state = s.recovery.snapshot()
    assert len(s.calls) == state['launches'] == 1
    assert state['shared_cooldowns'] and state['local_retries'] == 0


def test_competing_pending_operation_then_probe_can_resume(setup, monkeypatch):
    from backend.audit_agent import crawler_route
    from backend.audit_agent.account_operation_store import AccountOperationPending
    s = setup
    read = producer(s, [NETWORK, SUCCESS])
    with pytest.raises(RecoveryDeferred):
        s.runner.read('w', 'search', {}, read)
    def occupied(*args, **kwargs):
        raise AccountOperationPending()
    monkeypatch.setattr(crawler_route, 'recover_collection_transport', occupied)
    s.runner.probe_shared = s.runner.probe_shared_transport
    with pytest.raises(RecoveryDeferred) as blocked:
        s.runner.reconcile()
    assert blocked.value.reason == 'original_operation_pending'
    assert len(s.calls) == 1
    # Only the external probe boundary changes after the competing operation ends.
    monkeypatch.setattr(crawler_route, 'recover_collection_transport', lambda *a, **kw: 'offline-fresh-probe')
    s.runner.reconcile()
    assert s.runner.read('w', 'search', {}, read).contents
    assert len(s.calls) == 2 and s.calls[0] == s.calls[1]


def test_failed_detail_never_called_delivery_is_not_pending(setup):
    import json
    from pathlib import Path
    s = setup
    read = producer(s, [('network', 'shared', 'detail', 'PROXY_TRANSPORT_FAILED'),
                        ('empty', 'unknown', 'detail', 'READ_COMPLETE')])
    hooks = []
    def hook(*args):
        hooks.append(True)
    with pytest.raises(RecoveryDeferred):
        s.runner.read('w', 'detail', {}, read, hook)
    attempt = next(iter(s.recovery.snapshot()['attempts'].values()))
    assert not hooks
    assert json.loads(Path(attempt['read_result']['output_ref']).read_text())['delivery_pending'] is False
    resume(s)
    assert s.runner.read('w', 'detail', {}, read, hook).contents
    assert hooks == [True] and len(s.calls) == 2


@pytest.mark.parametrize('code', ['PROXY_TRANSPORT_FAILED', 'PROXY_CONNECTION_REFUSED'])
def test_creator_transport_requires_fresh_probe_and_preserves_cumulative_budget(setup, monkeypatch, code):
    from backend.audit_agent import crawler_route
    from backend.audit_agent.crawler_adapter import CrawlOutput
    s = setup
    typed_read = producer(s, [('network', 'shared', 'creator', code)] * 4
                            + [('empty', 'unknown', 'creator', 'READ_COMPLETE')])
    page = dict(version=1, creator_id='author', cursor='', next_cursor='',
                exhausted=True, ids=['123'])

    def read(claimed, route, directory):
        typed_read(claimed, route, directory)
        return CrawlOutput('dy', [], [], directory, creator_page=page)

    probes = []
    def probe(*args, **kwargs):
        probes.append(s.recovery.snapshot()['launches'])
        return 'offline-fresh-probe-' + str(probes[-1])
    monkeypatch.setattr(crawler_route, 'recover_collection_transport', probe)
    for launch in range(1, 5):
        with pytest.raises(RecoveryDeferred):
            s.runner.read('creator-page', 'creator', {}, read)
        state = s.recovery.snapshot()
        assert state['launches'] == len(s.calls) == launch
        assert state['shared_cooldowns']
        # No fresh probe means neither another launch nor account rotation.
        s.runner.probe_shared = None
        with pytest.raises(RecoveryDeferred):
            s.runner.reconcile()
        assert len(s.calls) == launch
        s.runner.probe_shared = s.runner.probe_shared_transport
        s.runner.reconcile()
        assert probes == list(range(1, launch + 1))
    output = s.runner.read('creator-page', 'creator', {}, read)
    assert output.creator_page == page and not output.contents
    assert s.calls[0] == s.calls[1] and s.calls[2] == s.calls[3]
    assert len(set(s.calls)) == 3
    state = s.recovery.snapshot()
    assert state['launches'] == 5 and state['local_retries'] == 2
    assert not state['shared_cooldowns']
    assert s.runner.read('creator-page', 'creator', {}, read).creator_page == page
    assert s.recovery.snapshot() == state and len(s.calls) == 5
