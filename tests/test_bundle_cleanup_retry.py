"""Original-owner cleanup stays serialized and cannot release uncertain resources."""
import multiprocessing
import os
import threading
import time
from concurrent.futures import Future

import pytest

from backend.task_admission import resources


def eventually(check, timeout=7):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(.02)
    assert check()


@pytest.fixture
def bundles(tmp_path, monkeypatch):
    monkeypatch.setattr(resources.settings, 'crawler_browser_profile_root', tmp_path / 'profiles')
    monkeypatch.setattr(resources, '_check_fresh_account', lambda *a, **kw: True)
    values = []
    def create(account):
        value = resources.ExecutionLeaseBundle('job-' + account, 'owner', account)
        assert value.acquire()
        values.append(value)
        return value
    yield create
    for value in values:
        if value._owner_pid == os.getpid():
            with value._lock:
                value._closers.clear()
            def released():
                try:
                    return not value._handles or value.close()
                except resources.ResourceBusy:
                    return False
            eventually(released)


def locked(account):
    handle = resources.acquire_account_handle('dy', account)
    if handle is None:
        return True
    handle.close()
    return False


def test_owner_retries_without_api_and_does_not_treat_pending_as_success(bundles):
    bundle = bundles('pending')
    stopped = threading.Event()
    polls = threading.Event()
    initial = []
    def close():
        initial.append(True)
        raise TimeoutError('browser still closing')
    def retry():
        assert resources.stopped_recovery_only.get()
        polls.set()
        return stopped.is_set()
    bundle.add_closer(close, retry=retry)
    with pytest.raises(TimeoutError):
        bundle.close()
    assert polls.wait(3)
    assert initial == [True]
    assert locked('pending')
    stopped.set()
    eventually(lambda: not locked('pending'))
    assert initial == [True]
    assert id(bundle) not in resources._failed_drains


def test_unknown_callback_never_runs_on_recovery_or_maintenance_thread(bundles):
    bundle = bundles('unknown')
    calls = []
    def close():
        calls.append(threading.get_ident())
        raise TimeoutError('unknown result')
    bundle.add_closer(close)
    with pytest.raises(TimeoutError):
        bundle.close()
    assert not resources._retry_failed_account_drains('unknown')
    time.sleep(.2)
    assert calls == [threading.get_ident()]
    assert locked('unknown')


def test_concurrent_close_has_one_inflight_and_no_bundle_lock_during_callback(bundles):
    bundle = bundles('serialized')
    entered = threading.Event()
    release = threading.Event()
    calls = []
    def close():
        calls.append(True)
        entered.set()
        assert release.wait(3)
    bundle.add_closer(close, retry=lambda: pytest.fail('must not poll active close'))
    thread = threading.Thread(target=bundle.close)
    thread.start()
    try:
        assert entered.wait(2)
        with pytest.raises(resources.ResourceBusy):
            bundle.close()
        assert bundle.poll_close() is False
        assert bundle._lock.acquire(timeout=.1)
        bundle._lock.release()
        assert bundle.pass_fds
        assert locked('serialized')
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive()
    assert calls == [True]
    assert not locked('serialized')


def test_pending_future_does_not_starve_another_bundle(bundles):
    pending = bundles('pending-future')
    other = bundles('other')
    future = Future()
    polls = threading.Event()
    def fail():
        raise TimeoutError('not complete')
    def poll():
        polls.set()
        return future.done() and future.result()
    pending.add_closer(fail, retry=poll)
    other.add_closer(fail, retry=lambda: True)
    with pytest.raises(TimeoutError):
        pending.close()
    with pytest.raises(TimeoutError):
        other.close()
    assert polls.wait(3)
    eventually(lambda: not locked('other'))
    assert locked('pending-future')
    assert resources._cleanup_thread.is_alive()
    assert len([t for t in threading.enumerate() if t.name == 'account-drain-maintenance']) == 1
    future.set_result(True)
    eventually(lambda: not locked('pending-future'))


def test_borrower_return_closes_outside_mutex_and_serializes_nested_borrowers(bundles):
    bundle = bundles('borrowed')
    checks = []
    def close():
        observed = threading.Event()
        def reader():
            with bundle._lock:
                observed.set()
        thread = threading.Thread(target=reader)
        thread.start()
        checks.append(observed.wait(.5))
        thread.join(1)
    bundle.add_closer(close)
    with bundle.borrow() as first:
        with first.borrow():
            assert bundle.close() is False
            assert locked('borrowed')
            assert checks == []
        assert checks == []
    assert checks == [True]
    assert not locked('borrowed')


def _fork_probe(bundle, connection):
    try:
        empty = not resources._failed_drains
        try:
            bundle.close()
        except resources.ResourceBusy:
            refused = True
        else:
            refused = False
        connection.send((empty, refused, bundle._owner_pid != os.getpid()))
    finally:
        connection.close()


def test_fork_cannot_run_parent_cleanup(bundles):
    bundle = bundles('forked')
    def fail():
        raise TimeoutError('pending')
    bundle.add_closer(fail)
    with pytest.raises(TimeoutError):
        bundle.close()
    entered, release = threading.Event(), threading.Event()
    def hold_parent_mutex():
        with bundle._lock:
            entered.set()
            release.wait(6)
    holder = threading.Thread(target=hold_parent_mutex)
    holder.start()
    assert entered.wait(2)
    context = multiprocessing.get_context('fork')
    parent, child = context.Pipe(duplex=False)
    process = context.Process(target=_fork_probe, args=(bundle, child))
    process.start()
    child.close()
    try:
        assert parent.poll(4)
        assert parent.recv() == (True, True, True)
        process.join(4)
        assert process.exitcode == 0
        assert locked('forked')
    finally:
        release.set()
        holder.join(2)
        if process.is_alive():
            process.kill(); process.join(3)
        parent.close()


def test_poll_exception_keeps_callback_cursor_and_original_fd(bundles):
    bundle = bundles('error')
    state = {'allow': False}
    final = []
    def fail():
        raise RuntimeError('unknown')
    def retry():
        if not state['allow']:
            raise RuntimeError('db unavailable')
        return True
    bundle.add_closer(lambda: final.append('release'), retry=lambda: (final.append('release'), True)[1])
    bundle.add_closer(fail, retry=retry)
    with pytest.raises(RuntimeError):
        bundle.close()
    time.sleep(.2)
    assert locked('error') and final == []
    state['allow'] = True
    eventually(lambda: not locked('error'))
    assert final == ['release']


def test_round_budget_rotates_past_slow_pending_prefix(bundles, monkeypatch):
    monkeypatch.setattr(resources, '_CLEANUP_MIN_DELAY', .001)
    monkeypatch.setattr(resources, '_CLEANUP_MAX_DELAY', .001)
    monkeypatch.setattr(resources, '_CLEANUP_ROUND_SECONDS', .01)
    def fail():
        raise TimeoutError('pending')
    def slow_poll():
        time.sleep(.025)
        return False
    for index in range(5):
        bundle = bundles('prefix-' + str(index))
        bundle.add_closer(fail, retry=slow_poll)
        with pytest.raises(TimeoutError):
            bundle.close()
    ready = bundles('tail-ready')
    ready.add_closer(fail, retry=lambda: True)
    with pytest.raises(TimeoutError):
        ready.close()
    eventually(lambda: not locked('tail-ready'), timeout=2)
    assert all(locked('prefix-' + str(index)) for index in range(5))
