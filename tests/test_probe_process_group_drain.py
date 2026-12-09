"""A drained group needs stop evidence, not a successful redundant signal."""
import errno
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from backend.audit_agent import crawler_route as route
from backend.task_admission.resources import stopped_recovery_only


@pytest.fixture
def group(monkeypatch):
    process = SimpleNamespace(pid=987654, returncode=0)
    state = SimpleNamespace(process=process, members='42 S\n', signals=[], waits=[], error=None)
    process.poll = lambda: process.returncode
    def wait(timeout):
        state.waits.append(timeout)
        return process.returncode
    process.wait = wait
    def listing(*args, **kwargs):
        assert args[0] == ['ps', '-axo', 'pgid=,stat=']
        assert kwargs['check'] is True and kwargs['timeout'] == 2
        if state.error is not None:
            raise state.error
        return SimpleNamespace(stdout=state.members)
    def send(pgid, sig):
        assert pgid == process.pid
        state.signals.append(sig)
        state.members = '42 S\n'
    monkeypatch.setattr(subprocess, 'run', listing)
    monkeypatch.setattr(os, 'killpg', send)
    return state


@pytest.mark.parametrize('members', ['42 S\n', '987654 Z\n', '987654 Z+\n42 S\n', '42 ?\n987654 Z\n'])
def test_exited_leader_and_no_live_members_do_not_require_a_signal(group, members):
    group.members = members
    route._stop_probe_process_group(group.process)
    assert group.process._audit_group_drained is True
    assert group.signals == []
    route._stop_probe_process_group(group.process)
    assert group.signals == []


def test_exited_leader_does_not_hide_a_live_descendant(group):
    group.members = '987654 S\n'
    route._stop_probe_process_group(group.process)
    assert group.signals == [signal.SIGTERM]
    assert group.process._audit_group_drained is True


@pytest.mark.parametrize('leader_running', [False, True])
def test_permission_denied_with_live_owner_or_member_stays_failed(group, monkeypatch, leader_running):
    group.process.returncode = None if leader_running else 0
    group.members = '42 S\n' if leader_running else '987654 S\n'
    error = PermissionError(errno.EPERM, 'denied')
    def deny(pgid, sig):
        group.signals.append(sig)
        raise error
    monkeypatch.setattr(os, 'killpg', deny)
    with pytest.raises(PermissionError) as caught:
        route._stop_probe_process_group(group.process)
    assert caught.value is error
    assert not getattr(group.process, '_audit_group_drained', False)
    assert not group.waits


@pytest.mark.parametrize('signal_phase', ['term', 'kill'])
def test_permission_error_after_last_member_exit_requires_fresh_proof(group, monkeypatch, signal_phase):
    group.members = '987654 S\n'
    clock = iter(range(0, 100, 3))
    monkeypatch.setattr(route.time, 'monotonic', lambda: next(clock))
    def exited(pgid, sig):
        group.signals.append(sig)
        if sig == (signal.SIGTERM if signal_phase == 'term' else signal.SIGKILL):
            group.members = '987654 Z\n'
            raise PermissionError(errno.EPERM, 'no eligible member')
    monkeypatch.setattr(os, 'killpg', exited)
    route._stop_probe_process_group(group.process)
    assert group.process._audit_group_drained is True
    assert group.signals == ([signal.SIGTERM] if signal_phase == 'term' else [signal.SIGTERM, signal.SIGKILL])
    assert group.waits == [3]


@pytest.mark.parametrize('failure', ['enumeration', 'after_denied'])
def test_missing_group_observation_never_certifies_drain(group, monkeypatch, failure):
    error = subprocess.CalledProcessError(1, ['ps'])
    if failure == 'enumeration':
        group.error = error
    else:
        group.members = '987654 S\n'
        def deny(pgid, sig):
            group.signals.append(sig)
            group.error = error
            raise PermissionError(errno.EPERM, 'denied')
        monkeypatch.setattr(os, 'killpg', deny)
    with pytest.raises(subprocess.CalledProcessError) as caught:
        route._stop_probe_process_group(group.process)
    assert caught.value is error
    assert not getattr(group.process, '_audit_group_drained', False)
    if failure == 'enumeration':
        assert not group.signals


@pytest.mark.parametrize('live', [False, True])
def test_owner_recovery_observes_only_and_never_signals(group, live):
    group.members = '987654 S\n' if live else '987654 Z\n'
    marker = stopped_recovery_only.set(True)
    try:
        if live:
            with pytest.raises(route.CollectionRouteError, match='PROXY_BUSY'):
                route._stop_probe_process_group(group.process)
            assert not getattr(group.process, '_audit_group_drained', False)
        else:
            route._stop_probe_process_group(group.process)
            assert group.process._audit_group_drained is True
        assert not group.signals
    finally:
        stopped_recovery_only.reset(marker)


@pytest.mark.parametrize('recovery', [False, True])
def test_previous_drain_does_not_authorize_a_reappearing_group(group, recovery):
    route._stop_probe_process_group(group.process)
    group.members = '987654 S\n'
    marker = stopped_recovery_only.set(recovery)
    try:
        with pytest.raises(route.CollectionRouteError, match='PROXY_BUSY'):
            route._stop_probe_process_group(group.process)
        assert not group.signals
    finally:
        stopped_recovery_only.reset(marker)


def test_forged_drained_flag_cannot_hide_a_live_group(group):
    group.process._audit_group_drained = True
    group.members = '987654 S\n'
    with pytest.raises(route.CollectionRouteError, match='PROXY_BUSY'):
        route._stop_probe_process_group(group.process)
    assert not group.signals


@pytest.mark.parametrize('members', ['987654', '987654 ???\n', 'unparseable row extra\n'])
def test_malformed_observation_never_certifies_drain(group, members):
    group.members = members
    with pytest.raises(route.CollectionRouteError, match='PROXY_BUSY'):
        route._stop_probe_process_group(group.process)
    assert not group.signals


def test_previous_drain_still_requires_successful_observation(group):
    route._stop_probe_process_group(group.process)
    group.error = subprocess.TimeoutExpired(['ps'], 2)
    with pytest.raises(subprocess.TimeoutExpired):
        route._stop_probe_process_group(group.process)
    assert not group.signals


def test_group_reappearing_during_the_same_stop_cannot_receive_sigkill(group, monkeypatch):
    observations = iter(['987654 S\n', '987654 Z\n', '987654 S\n'])
    monkeypatch.setattr(subprocess, 'run', lambda *a, **k:
        SimpleNamespace(stdout=next(observations, '987654 S\n')))
    with pytest.raises(route.CollectionRouteError, match='PROXY_BUSY'):
        route._stop_probe_process_group(group.process)
    assert group.signals == [signal.SIGTERM]


@pytest.mark.parametrize('members', ['', '  \n\t\n'])
def test_empty_successful_ps_output_is_not_a_group_absence_proof(group, members):
    group.members = members
    with pytest.raises(route.CollectionRouteError, match='PROXY_BUSY'):
        route._stop_probe_process_group(group.process)
    assert not group.signals


def test_real_exited_leader_with_zombie_descendant_is_drained(tmp_path, monkeypatch):
    """Keep a zombie in the original group after reaping its leader, without mocks.

    The zombie's parent is our private child in a separate group in the same
    session. A control pipe tells it to reap and exit; no unrelated PID is killed.
    """
    from backend.audit_agent.crawler_child_outputs import ChildOutputSpool
    state = tmp_path / 'state'
    state.mkdir(mode=0o700)
    destination = tmp_path / 'published'
    destination.mkdir()
    spool = ChildOutputSpool.create(state, os.geteuid(), os.getegid(), destination, 10000, 10)
    media = spool.child_root / 'douyin/videos/final.mp4'
    media.parent.mkdir(parents=True)
    media.write_bytes(b'final')
    ready = tmp_path / 'ready.json'
    done = tmp_path / 'done'
    read_fd, write_fd = os.pipe()
    script = r'''
import json, os, sys, time
from pathlib import Path
ready, done, control = Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3])
leader = os.getpid()
keeper = os.fork()
if keeper == 0:
    os.setpgid(0, 0)
    ack_r, ack_w = os.pipe()
    zombie = os.fork()
    if zombie == 0:
        os.close(ack_r)
        os.setpgid(0, leader)
        os.write(ack_w, b'1')
        os._exit(0)
    os.close(ack_w)
    assert os.read(ack_r, 1) == b'1'
    os.close(ack_r)
    ready.write_text(json.dumps(dict(leader=leader, keeper=os.getpid(), zombie=zombie)))
    os.close(1); os.close(2)
    os.read(control, 1)
    os.waitpid(zombie, 0)
    done.write_text('reaped')
    os._exit(0)
deadline = time.monotonic() + 5
while not ready.exists():
    assert time.monotonic() < deadline
    time.sleep(.01)
os._exit(0)
'''
    process = subprocess.Popen([sys.executable, '-c', script, str(ready), str(done), str(read_fd)],
        start_new_session=True, pass_fds=(read_fd,), env={'PATH': '/usr/bin:/bin'})
    os.close(read_fd)
    try:
        spool.bind_process_group(process)
        assert process.wait(timeout=8) == 0
        identity = json.loads(ready.read_text())
        assert identity['leader'] == process.pid
        deadline = time.monotonic() + 5
        while True:
            listing = subprocess.run(['ps', '-axo', 'pid=,pgid=,stat='], capture_output=True,
                                     text=True, check=True, timeout=2).stdout
            members = [line.split() for line in listing.splitlines()
                       if len(line.split()) == 3 and line.split()[1] == str(process.pid)]
            if members and all(row[2].startswith('Z') for row in members):
                break
            assert time.monotonic() < deadline
            time.sleep(.01)
        assert {int(row[0]) for row in members} == {identity['zombie']}
        signals = []
        original = os.killpg
        def observed(pgid, sig):
            signals.append(sig)
            return original(pgid, sig)
        monkeypatch.setattr(os, 'killpg', observed)
        route._stop_probe_process_group(process)
        assert process._audit_group_drained is True
        spool.sync_final()
        spool.cleanup()
        assert (destination / 'douyin/videos/final.mp4').read_bytes() == b'final'
        assert not spool.child_root.exists()
        assert signals == []
    finally:
        os.write(write_fd, b'1')
        os.close(write_fd)
        deadline = time.monotonic() + 5
        while not done.exists() and time.monotonic() < deadline:
            time.sleep(.01)
        assert done.read_text() == 'reaped'
