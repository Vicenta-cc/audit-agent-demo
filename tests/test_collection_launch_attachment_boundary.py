"""Legacy launch account reads remain local and fenced across attachment setup."""
import sqlite3
import time
import pytest

from backend.investigation_creation.execution_health import health_context
from backend.task_admission.store import AdmissionError
from tests.test_on_demand_accounts import pool_setup


def test_untyped_binding_added_after_attachment_setup_fences_without_cross_read(pool_setup, monkeypatch):
    s = pool_setup
    admission = s.admission
    with admission.connect() as db:
        db.execute("UPDATE task_admissions SET resource_account_id='' WHERE task_id='run'")
    connect = admission.connect
    opened = []
    class Connection:
        def __init__(self, raw):
            self.raw = raw
        def __getattr__(self, name):
            return getattr(self.raw, name)
        def execute(self, sql, *args):
            if sql == 'BEGIN IMMEDIATE':
                with sqlite3.connect(admission.db_path) as changed:
                    changed.execute("UPDATE task_admissions SET resource_account_id=? WHERE task_id='run'",(s.ids[0],))
            return self.raw.execute(sql, *args)
    def factory(**kwargs):
        db = Connection(connect(**kwargs))
        opened.append(db)
        return db
    monkeypatch.setattr(admission, 'connect', factory)
    with pytest.raises(AdmissionError) as caught:
        admission.collection_launch('run','claim')
    assert caught.value.code == 'EXECUTION_FENCED'
    assert len(opened) == 1
    with pytest.raises(sqlite3.ProgrammingError):
        opened[0].execute('SELECT 1')
    with sqlite3.connect(admission.db_path) as db:
        assert db.execute("SELECT collection_phase FROM task_admissions WHERE task_id='run'").fetchone()[0] == 'NOT_STARTED'


def test_untyped_account_writer_conflict_releases_control_writer_before_retry(pool_setup, monkeypatch):
    s = pool_setup
    s.health.deadline = time.monotonic()+2
    blocker = sqlite3.connect(s.accounts.db_path)
    blocker.execute('BEGIN IMMEDIATE')
    opened, checks = [], []
    connect = s.admission.connect
    def factory(**kwargs):
        db = connect(**kwargs)
        opened.append(db)
        return db
    monkeypatch.setattr(s.admission, 'connect', factory)
    def checkpoint_once(**kwargs):
        with pytest.raises(sqlite3.ProgrammingError):
            opened[-1].execute('SELECT 1')
        # The failed multi-database BEGIN must release the main/control writer.
        with sqlite3.connect(s.admission.db_path, timeout=0) as control_writer:
            control_writer.execute('BEGIN IMMEDIATE')
        s.health.checkpoint()
        checks.append(1)
        blocker.rollback()
    s.health.checkpoint_once = checkpoint_once
    try:
        with health_context(s.health):
            assert s.admission.collection_launch('run','claim') is True
    finally:
        blocker.close()
    assert checks == [1] and len(opened) == 2
    with sqlite3.connect(s.admission.db_path) as db:
        assert db.execute("SELECT collection_phase,resource_account_id FROM task_admissions WHERE task_id='run'").fetchone() == ('MAY_HAVE_STARTED',s.ids[0])
