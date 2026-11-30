"""Summary-only SQLite read contention, with an independent private writer."""
import json
import sqlite3
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from backend.audit_agent.collection_recovery_store import CollectionRecoveryStore
from backend.audit_agent.collection_recovery_reporting import read_recovery_summary
from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
from backend.investigation_creation.errors import LeaseLostError
from tests.test_collection_recovery_reporting import ledger


@pytest.mark.parametrize('outcome', ['released', 'held', 'deadline', 'claim_lost', 'cancelled'])
def test_summary_read_bounded_independent_writer(tmp_path, monkeypatch, outcome):
    path = tmp_path/'private.sqlite3'
    CollectionRecoveryStore.install(path)
    state = ledger(); state['works'] = {}
    with sqlite3.connect(path) as db:
        db.execute('INSERT INTO collection_recovery_runs VALUES (?,1,?)', ('run', json.dumps(state)))
        db.execute('CREATE TABLE authority (claim TEXT,cancelled INTEGER)')
        db.execute("INSERT INTO authority VALUES ('claim',0)")
    class Health:
        deadline = time.monotonic() + 3
        def check(self):
            if time.monotonic() >= self.deadline:
                raise LeaseLostError('deadline')
        def checkpoint_once(self, *, timeout):
            self.check()
            with sqlite3.connect(path, timeout=timeout) as db:
                claim, cancelled = db.execute('SELECT * FROM authority').fetchone()
            if claim != 'claim' or cancelled:
                raise LeaseLostError('authority changed')
    health = Health()
    recovery = CollectionRecoveryStore(path, 'run', 'claim', local_health_check=health.check)
    original = recovery._snapshot
    child, timer, calls = [], [], []
    code = """import sqlite3,sys
c=sqlite3.connect(sys.argv[1]);c.execute('BEGIN EXCLUSIVE');print('held',flush=True)
a=sys.stdin.readline().strip()
if a=='claim_lost':c.execute("UPDATE authority SET claim='replacement'")
if a=='cancelled':c.execute('UPDATE authority SET cancelled=1')
c.commit();c.close()
"""
    def snapshot():
        calls.append(True)
        if len(calls) == 1:
            proc = subprocess.Popen([sys.executable,'-c',code,str(path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            child.append(proc)
            assert proc.stdout.readline().strip() == 'held'
            if outcome == 'deadline':
                # Start the shortened authority window only after process startup
                # and lock acquisition, so this measures retry expiry itself.
                health.deadline = time.monotonic() + .035
            if outcome not in {'held', 'deadline'}:
                def release():
                    proc.stdin.write(outcome+'\n'); proc.stdin.flush()
                timer.append(threading.Timer(.05, release)); timer[0].start()
        return original()
    monkeypatch.setattr(recovery, '_snapshot', snapshot)
    validated = []
    started = time.monotonic()
    try:
        if outcome == 'released':
            summary = read_recovery_summary(recovery, None, check=health.check, health=health,
                validate_state=lambda value: validated.append(value))
            assert summary['auth_failures'] == state['auth_failures']
            assert len(validated) == 1 and len(calls) > 1
        else:
            with pytest.raises(RecoveryDeferred if outcome == 'held' else LeaseLostError):
                read_recovery_summary(recovery, None, check=health.check, health=health)
        assert time.monotonic()-started < .6
    finally:
        for t in timer:t.join()
        if child:
            if not timer:
                child[0].stdin.write('released\n'); child[0].stdin.flush()
            assert child[0].wait(timeout=3) == 0
    assert original() == state


@pytest.mark.parametrize('failure', ['nonbusy', 'unconfirmed_close'])
def test_summary_never_retries_without_closed_busy_proof(monkeypatch, failure):
    calls = []
    error = sqlite3.OperationalError('private failure')
    error.sqlite_errorcode = sqlite3.SQLITE_IOERR if failure == 'nonbusy' else sqlite3.SQLITE_BUSY
    if failure == 'nonbusy':error.recovery_snapshot_read_closed = True
    def snapshot():
        calls.append(True)
        raise error
    health = SimpleNamespace(deadline=time.monotonic()+1, check=lambda:None)
    with pytest.raises(RecoveryDeferred) as deferred:
        read_recovery_summary(SimpleNamespace(_snapshot=snapshot),None,check=lambda:None,health=health)
    assert calls == [True] and deferred.value.__cause__ is error


def test_snapshot_close_failure_replaces_busy_without_retry_proof(tmp_path, monkeypatch):
    import backend.audit_agent.collection_recovery_store as module
    busy = sqlite3.OperationalError('busy'); busy.sqlite_errorcode=sqlite3.SQLITE_BUSY
    close = sqlite3.OperationalError('close'); close.sqlite_errorcode=sqlite3.SQLITE_IOERR
    class Connection:
        def execute(self,*args):raise busy
        def close(self):raise close
    monkeypatch.setattr(module.sqlite3,'connect',lambda *args,**kwargs:Connection())
    recovery=CollectionRecoveryStore(tmp_path/'private','run','claim',local_health_check=lambda:None)
    with pytest.raises(sqlite3.OperationalError) as error:recovery.snapshot()
    assert error.value is close and not getattr(error.value,'recovery_snapshot_read_closed',False)


from tests.test_execution_heartbeat_continuity import store


def test_real_heartbeat_claim_replacement_during_summary_read(store, monkeypatch):
    from backend.investigation_creation.worker import _LeaseHeartbeat
    CollectionRecoveryStore.install(store.db_path)
    state=ledger();state['works']={}
    with store._connect() as db:
        db.execute('INSERT INTO collection_recovery_runs VALUES (?,1,?)',('run',json.dumps(state)))
    summary_rejected = []
    # Both the summary checkpoint and heartbeat context exit must reject the
    # replaced claim; catching the former must not hide the latter.
    with pytest.raises(LeaseLostError), _LeaseHeartbeat(store,'run','claim',interval_seconds=.05) as health:
        recovery=CollectionRecoveryStore(store.db_path,'run','claim',local_health_check=health.check)
        original=recovery._snapshot
        processes=[];timers=[]
        code="""import sqlite3,sys
c=sqlite3.connect(sys.argv[1]);c.execute('BEGIN EXCLUSIVE');print('held',flush=True)
sys.stdin.readline();c.execute("UPDATE investigation_runs SET claim_token='replacement' WHERE id='run'");c.commit();c.close()
"""
        def snapshot():
            if not processes:
                p=subprocess.Popen([sys.executable,'-c',code,str(store.db_path)],stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True)
                processes.append(p);assert p.stdout.readline().strip()=='held'
                timer=threading.Timer(.05,lambda:(p.stdin.write('\n'),p.stdin.flush()))
                timers.append(timer);timer.start()
            return original()
        monkeypatch.setattr(recovery,'_snapshot',snapshot)
        try:
            with pytest.raises(LeaseLostError):
                read_recovery_summary(recovery,None,check=health.checkpoint,health=health)
            summary_rejected.append(True)
        finally:
            for timer in timers:timer.join()
            for process in processes:assert process.wait(timeout=3)==0
    assert summary_rejected == [True]
