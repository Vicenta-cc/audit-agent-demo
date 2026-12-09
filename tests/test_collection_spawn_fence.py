"""No browser/network: real account FDs and separate control/auth/account DBs."""
import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from test_on_demand_accounts import pool_setup
from test_task_admission import stack, make_run
from backend.audit_agent.account_operation_guard import protected_account_operation
from backend.audit_agent.crawler_read_operation import bind_read_operation
from backend.investigation_creation.execution_health import health_context
from backend.investigation_creation.errors import LeaseLostError
from backend.task_admission import execution, resources
from backend.task_admission.store import AdmissionError


@pytest.fixture
def launch_setup(pool_setup, monkeypatch):
    item=pool_setup
    import time
    item.health.deadline = time.monotonic() + 5
    with item.admission.connect() as db:
        db.execute('UPDATE task_admissions SET payload_json=? WHERE task_id=?',
                   (json.dumps(dict(platform='dy',crawl_mode='search',collection_recovery_protocol=1)),'run'))
    import subprocess
    item.real_popen=subprocess.Popen
    spawned=[]
    def popen(*args,**kwargs):
        row=item.admission.for_task('run')
        spawned.append(row)
        return SimpleNamespace(pid=123)
    monkeypatch.setattr('subprocess.Popen',popen)
    item.spawned=spawned
    return item


@contextmanager
def operation(item, *, job='job', owner=None):
    account=item.ids[1]
    with resources.account_lease('dy',account,account_store=item.accounts) as acquired:
        assert acquired
        with protected_account_operation(item.accounts,account,token='operation-B',job_id=job,
                                         owner_id=owner or item.owners[0],stopped_check=lambda:True) as protected:
            try:
                with execution.execution_context(item.admission,'run','claim'), health_context(item.health):
                    yield protected
            finally:
                protected.confirm_non_auth_failure()


def read(item, **overrides):
    args=dict(operation_token='operation-B',attempt_id='attempt-B',payload_hash='payload',
              account_id=item.ids[1],phase='search')
    args.update(overrides)
    return bind_read_operation(**args)


def test_actual_B_grant_replaces_revoked_A_at_atomic_launch(launch_setup):
    item=launch_setup
    item.auth.unregister_crawler_account(item.ids[0])
    with operation(item),read(item):
        assert execution.launch_crawler(['offline']).pid == 123
    assert len(item.spawned)==1
    assert item.spawned[0]['resource_account_id']==item.ids[1]
    assert item.spawned[0]['collection_phase']=='MAY_HAVE_STARTED'


@pytest.mark.parametrize('fault',['account','token','job','owner','db','missing_fd','cancel','admission_claim','run_claim','revoked_B','generation','marker'])
def test_mismatched_or_revoked_identity_never_spawns(launch_setup, fault, monkeypatch):
    item=launch_setup
    with operation(item,job='wrong' if fault=='job' else 'job',owner=item.owners[1] if fault=='owner' else None):
        old=item.admission.for_task('run')
        account=item.accounts.get(item.ids[1])
        if fault=='db':
            monkeypatch.setattr(item.admission,'account_db',item.admission.db_path)
        if fault=='revoked_B':
            item.auth.unregister_crawler_account(item.ids[1])
        if fault=='generation':
            with item.accounts._connect() as db:
                db.execute('UPDATE crawler_accounts SET auth_state_revision=auth_state_revision+1 WHERE id=?',(item.ids[1],))
        with item.admission.connect() as db:
            if fault=='cancel': db.execute("UPDATE task_admissions SET decision='CANCELLED'")
            if fault=='admission_claim': db.execute("UPDATE task_admissions SET execution_token='other'")
            if fault=='run_claim': db.execute("UPDATE investigation_runs SET claim_token='other'")
            if fault=='marker': db.execute("UPDATE task_admissions SET payload_json='{}'")
        held=resources._held.set(()) if fault=='missing_fd' else None
        try:
            with read(item,account_id=item.ids[0] if fault=='account' else item.ids[1],
                      operation_token='wrong' if fault=='token' else 'operation-B'):
                with pytest.raises((AdmissionError, LeaseLostError)):
                    execution.launch_crawler(['offline'])
            assert not item.spawned
            assert item.admission.for_task('run')['collection_phase']=='NOT_STARTED'
            assert item.admission.for_task('run')['resource_account_id']==item.ids[0]
        finally:
            if held is not None: resources._held.reset(held)
            if fault=='generation':
                with item.accounts._connect() as db:
                    db.execute('UPDATE crawler_accounts SET auth_state_revision=? WHERE id=?',(account['auth_state_revision'],item.ids[1]))


def test_read_binding_without_protected_operation_is_not_authority(launch_setup):
    item=launch_setup
    with execution.execution_context(item.admission,'run','claim'),health_context(item.health),read(item):
        with pytest.raises(AdmissionError):
            execution.launch_crawler(['offline'])
    assert not item.spawned


def test_legacy_launch_still_checks_primary_grant(launch_setup):
    item=launch_setup
    item.auth.unregister_crawler_account(item.ids[0])
    with execution.execution_context(item.admission,'run','claim'):
        with pytest.raises(AdmissionError):
            execution.launch_crawler(['offline'])
    assert not item.spawned


@pytest.mark.parametrize('platform,triage,expected',[('dy','select',1),('dy','compare',1),('dy','off',None),('xhs','select',None)])
def test_new_confirmation_marker_only_in_admission_copy(stack,monkeypatch,platform,triage,expected):
    creation,_,owners=stack
    monkeypatch.setattr(resources.settings,'triage_mode',triage)
    run=make_run(creation,owners[0],'marker',platform=platform)
    admission=creation.admission.for_task(run.id)
    assert json.loads(admission['payload_json']).get('collection_recovery_protocol')==expected
    with creation._connect() as db:
        snapshot=json.loads(db.execute('SELECT confirmed_configuration_json FROM investigation_runs WHERE id=?',(run.id,)).fetchone()[0])
    assert 'collection_recovery_protocol' not in snapshot['execution']


def test_wrong_inode_handle_is_not_account_lock(launch_setup,tmp_path):
    item=launch_setup
    with operation(item),read(item):
        with (tmp_path/'wrong.lock').open('a+b') as wrong:
            marker=resources._held.set(((resources.account_lock_path('dy',item.ids[1]).resolve(),wrong),))
            try:
                with pytest.raises(AdmissionError,match='账号锁'):
                    execution.launch_crawler(['offline'])
            finally:
                resources._held.reset(marker)
    assert not item.spawned


def test_account_database_busy_does_not_cross_launch_barrier(launch_setup):
    import sqlite3
    import time
    item=launch_setup
    with operation(item),read(item):
        blocker=sqlite3.connect(item.accounts.db_path)
        blocker.execute('BEGIN IMMEDIATE')
        started=time.monotonic()
        try:
            with pytest.raises(sqlite3.OperationalError):
                execution.launch_crawler(['offline'])
            assert time.monotonic()-started < 1
        finally:
            blocker.rollback()
            blocker.close()
    assert not item.spawned
    assert item.admission.for_task('run')['collection_phase']=='NOT_STARTED'


def test_identity_only_context_cannot_impersonate_protected_operation(launch_setup):
    from backend.audit_agent.account_operation_guard import account_operation_identity
    item=launch_setup
    with resources.account_lease('dy',item.ids[1],account_store=item.accounts) as held:
        assert held
        intent=item.accounts.begin_account_operation(item.ids[1],'operation-B',job_id='job',owner_id=item.owners[0])
        try:
            with account_operation_identity(item.accounts,intent),read(item),execution.execution_context(item.admission,'run','claim'),health_context(item.health):
                with pytest.raises(AdmissionError):
                    execution.launch_crawler(['offline'])
        finally:
            item.accounts.settle_account_operation('operation-B',outcome='non_auth_error')
    assert not item.spawned


def test_another_process_holding_account_lock_fences_spawn(launch_setup):
    import fcntl
    import subprocess
    import sys
    item=launch_setup
    with operation(item),read(item):
        path=resources.account_lock_path('dy',item.ids[1]).resolve()
        handle=next(h for key,h in resources._held.get() if key==path)
        fcntl.flock(handle.fileno(),fcntl.LOCK_UN)
        child=item.real_popen([sys.executable,'-c',
            "import fcntl,sys; f=open(sys.argv[1],'a+b'); fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB); print('held',flush=True); sys.stdin.read()",
            str(path)],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        try:
            assert child.stdout.readline().strip()=='held'
            with pytest.raises(AdmissionError,match='账号锁'):
                execution.launch_crawler(['offline'])
            assert not item.spawned
        finally:
            child.communicate('',timeout=5)
            fcntl.flock(handle.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
