"""A clean startup retry cannot acquire another account merely because A is busy."""
from contextlib import ExitStack, contextmanager
from dataclasses import replace
import json
import os
import sqlite3

import pytest

from backend.audit_agent.crawler_read_operation import current_read_operation, CrawlerReadError
from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
from backend.audit_agent.crawler_route import RouteCapacityBusy
from backend.task_admission.store import AdmissionStore, CollectionLaunchUncommitted
from tests.test_on_demand_accounts import pool_setup, busy as hold_account
from test_collection_recovery_runner import setup, producer, SUCCESS, AUTH
from test_managed_route_integration import managed
from test_startup_rejection_protocol import ack_request


@pytest.mark.parametrize('kind,mode', [
    ('startup', 'release'), ('startup', 'exhaust'), ('startup', 'reentry'),
    ('launch_busy', 'release'), ('launch_busy', 'exhaust'),
    ('startup', 'switch_after_retry'), ('launch_busy', 'switch_after_retry'),
    ('launch_busy', 'capacity_release'), ('launch_busy', 'capacity_exhaust'),
    ('launch_busy', 'capacity_switch_after_retry'),
])
def test_clean_startup_retry_waits_for_original_account(setup, tmp_path, monkeypatch, kind, mode):
    s = setup
    capacity = mode.startswith('capacity_')
    switching = mode.endswith('switch_after_retry')
    exhausting = mode.endswith('exhaust')
    first = s.ids[0]
    success = producer(s, [SUCCESS])
    after_retry = producer(s, [AUTH, SUCCESS]) if switching else success
    read_accounts, waits = [], []
    original_claim, original_route = s.pool.claim, s.runner.route_factory
    release = None
    claim_calls = 0
    original_sleep = s.pool.sleep
    original_plan = s.recovery.snapshot()['plan']
    s.health.checkpoint_once = lambda **kwargs: s.health.checkpoint()

    with ExitStack() as cleanup:
        @contextmanager
        def claim(*args, **kwargs):
            nonlocal release, claim_calls
            claim_calls += 1
            if mode == 'reentry' and claim_calls == 2:
                raise RecoveryDeferred('test_current_call_ended')
            with original_claim(*args, **kwargs) as claimed:
                yield claimed
            # Only after the original guard/FD has ended can the competitor own A.
            if claim_calls == 1 or (capacity and claim_calls == 2):
                release = cleanup.enter_context(hold_account(first))
        monkeypatch.setattr(s.pool, 'claim', claim)

        def wait(seconds):
            waits.append(seconds)
            if exhausting and (not capacity or claim_calls >= 3):
                s.clock[0] += s.recovery.snapshot()['plan']['wait_limit_ms'] + 1
            else:
                assert release is not None
                release()
            original_sleep(seconds)
        monkeypatch.setattr(s.pool, 'sleep', wait)

        @contextmanager
        def route(account):
            if capacity and claim_calls == 2:
                assert account == first
                raise RouteCapacityBusy('route_capacity')
            with original_route(account) as bundle:
                bundle.snapshot = replace(managed(tmp_path), account_id=account,
                    operation_id=bundle.snapshot.operation_id)
                yield bundle
        s.runner.route_factory = route

        def read(claimed, route, directory):
            read_accounts.append(claimed.account['id'])
            if len(read_accounts) > 1:
                return after_retry(claimed, route, directory)
            operation = current_read_operation()
            if kind == 'launch_busy':
                from backend.audit_agent.account_operation_guard import current_protected_account_binding
                store = s.admission
                account_db, identity = current_protected_account_binding()
                original_connect = store.connect
                monkeypatch.setattr(store, 'connect', lambda **kw: original_connect(timeout=0))
                with sqlite3.connect(store.db_path) as blocker:
                    blocker.execute('BEGIN IMMEDIATE')
                    try:
                        store.collection_launch(s.health.run_id, s.health.claim_token,
                            account_id=first, operation_identity=identity, account_db=account_db)
                    except CollectionLaunchUncommitted as error:
                        operation.register_uncommitted_launch(error, route=route, health=s.health)
                        raise
            operation.environment(first)
            proof = operation.register_startup_rejection(stage='route_ack', snapshot=route.snapshot,
                health=s.health, pid=os.getpid(), request=ack_request(route.snapshot))
            record = dict(version=1, identity=operation.identity.__dict__, status='failed',
                kind='startup_rejected', scope='unknown', code='ROUTE_START_EXPIRED',
                cleanup_complete=True, producer_phase='browser_start', internal_startup_retries=0,
                effect='read', startup_rejection=proof)
            os.write(operation.pass_fds[0], json.dumps(record).encode())
            operation.capture_after_drain()
            operation._adapter_returned = True
            raise CrawlerReadError(operation)

        if mode == 'reentry':
            with pytest.raises(RecoveryDeferred, match='SUPPLEMENT_DEFERRED'):
                s.runner.read('work', 'search', {}, read)
            assert read_accounts == [first]
        if exhausting:
            with pytest.raises(RecoveryDeferred):
                s.runner.read('work', 'search', {}, read)
            assert read_accounts == [first]
        else:
            assert s.runner.read('work', 'search', {}, read).contents == [{'id':'one'}]
            assert read_accounts[:2] == [first, first]
            if switching:
                assert len(read_accounts) == 3 and read_accounts[2] != first
            else:
                assert len(read_accounts) == 2
        assert len(waits) == (2 if capacity else 1), 'must wait for A at every account reacquisition'
        state = s.recovery.snapshot()
        assert state['auth_failures'] == int(switching)
        assert state['launches'] == (1 if exhausting else 3 if switching else 2)
        assert state['plan'] == original_plan
        if not exhausting:
            # The requirement belongs to this failed work, never the next keyword.
            with hold_account(first):
                before = len(waits)
                result = s.runner.read('new-work', 'search', {}, success)
                assert result.contents == [{'id':'one'}]
                assert s.calls[-1] != first
                assert len(waits) == before
