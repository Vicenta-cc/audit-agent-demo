"""Publication retries only proven-uncommitted intent, never the publisher."""
from contextlib import contextmanager
import sqlite3
from types import SimpleNamespace

import pytest

from backend.audit_agent.collection_wait import bind_on_health, RecoveryWaitExhausted
from backend.investigation_creation.execution_health import health_context
from backend.investigation_creation.worker import _LeaseHeartbeat
from backend.task_admission.store import AdmissionStore, AdmissionError
from tests.test_execution_heartbeat_continuity import store
from test_task_admission import stack, make_run, worker_for, FakeExecutionAdapter
from backend.investigation_creation.adapters import R31ReportAdapter
from backend.investigation_creation.contracts import RunStatus
from backend.reporting.store import ReportStore


@pytest.fixture
def publication(store, tmp_path, monkeypatch):
    admission = AdmissionStore(tmp_path / 'admission.sqlite3', enabled=False)
    row = admission.enqueue(owner='owner', task_id='task', kind='legacy', key='key', payload={}, job_id='job')
    admission.start('task', 'claim')
    health = _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30)
    controller = bind_on_health(health, db_path=store.db_path, run_id='run', claim_token='claim')
    connections, statements, busy = [], [], []
    state = SimpleNamespace(admission=admission, health=health, controller=controller,
        connections=connections, statements=statements, busy=busy, blocker=None,
        release=False, before_release=None, failure=None, row=row, yields=[])

    class Connection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            try:
                return super().execute(sql, *args, **kwargs)
            except sqlite3.OperationalError as error:
                if getattr(error, 'sqlite_errorcode', 0) & 255 == sqlite3.SQLITE_BUSY:
                    busy.append(error)
                    if state.release:
                        if state.before_release is not None:
                            state.before_release(state.blocker)
                            state.blocker.commit()
                        else:
                            state.blocker.rollback()
                raise

        def commit(self):
            super().commit()
            if state.failure == 'commit_ack':
                raise sqlite3.OperationalError('commit acknowledgement lost')

        def rollback(self):
            if state.failure == 'rollback':
                raise sqlite3.OperationalError('rollback unavailable')
            return super().rollback()

        def close(self):
            if state.failure == 'close':
                raise sqlite3.OperationalError('close unavailable')
            return super().close()

        def __exit__(self, typ, value, traceback):
            if typ is None:
                self.commit()
            else:
                self.rollback()
            return False

    def connect(**kwargs):
        db = sqlite3.connect(admission.db_path, timeout=0, factory=Connection)
        db.row_factory = sqlite3.Row
        db.set_trace_callback(statements.append)
        connections.append(db)
        return db
    monkeypatch.setattr(admission, 'connect', connect)
    yield state
    for db in connections:
        try:
            sqlite3.Connection.rollback(db)
        except sqlite3.ProgrammingError:
            pass
        sqlite3.Connection.close(db)


@contextmanager
def writer(s):
    db = sqlite3.connect(s.admission.db_path, timeout=0)
    db.execute('BEGIN IMMEDIATE')
    s.blocker = db
    try:
        yield db
    finally:
        db.rollback()
        db.close()


def publish(s, *, token='claim', version='version'):
    with health_context(s.health), s.admission.publication('job', version, token):
        s.yields.append(version)


def decision(s):
    with sqlite3.connect(s.admission.db_path) as db:
        return db.execute('SELECT decision,report_version_id FROM task_admissions').fetchone()


def test_native_intent_busy_retries_once_and_yields_once(publication):
    s = publication
    s.release = True
    with writer(s):
        publish(s)
    assert len(s.busy) == 1
    assert s.yields == ['version']
    assert decision(s) == ('PUBLISHED', 'version')
    assert s.controller.used_ms >= 10 and not s.controller.active


def test_intent_busy_consumes_existing_budget_without_publishing(publication):
    s = publication
    s.controller.limit_ms = 5
    with writer(s), pytest.raises(RecoveryWaitExhausted) as caught:
        publish(s)
    assert caught.value.reason == 'wait_budget_exhausted'
    assert s.busy and not s.yields
    assert s.controller.used_ms == 5 and not s.controller.active
    assert decision(s) == ('OPEN', '')


def test_committed_intent_lost_ack_is_unknown_and_never_yields(publication):
    s = publication
    s.failure = 'commit_ack'
    with pytest.raises(sqlite3.OperationalError, match='acknowledgement'):
        publish(s)
    assert len(s.connections) == 1 and not s.yields
    assert s.statements.count('COMMIT') == 1
    assert decision(s) == ('PUBLISHING', 'version')
    assert s.controller.used_ms == 0


def test_native_commit_busy_does_not_retry_or_publish(publication):
    s = publication
    reader = sqlite3.connect(s.admission.db_path, timeout=0)
    reader.execute('BEGIN')
    reader.execute('SELECT * FROM task_admissions').fetchall()
    try:
        with pytest.raises(sqlite3.OperationalError) as caught:
            publish(s)
        assert caught.value.sqlite_errorcode & 255 == sqlite3.SQLITE_BUSY
    finally:
        reader.rollback()
        reader.close()
    assert len(s.connections) == 1 and not s.yields
    assert s.statements.count('COMMIT') == 1
    assert decision(s) == ('OPEN', '')
    assert s.controller.used_ms == 0


@pytest.mark.parametrize('failure', ['rollback', 'close'])
def test_cleanup_failure_blocks_reentry(publication, failure):
    s = publication
    s.failure = failure
    with writer(s), pytest.raises(sqlite3.OperationalError):
        publish(s)
    assert len(s.busy) == 1 and len(s.connections) == 1
    assert not s.yields and decision(s) == ('OPEN', '')
    assert s.controller.used_ms == 0


@pytest.mark.parametrize('fence', ['cancel', 'token', 'version'])
def test_publication_fences_prevent_yield(publication, fence):
    s = publication
    with sqlite3.connect(s.admission.db_path) as db:
        if fence == 'cancel':
            db.execute("UPDATE task_admissions SET decision='CANCELLED'")
        elif fence == 'version':
            db.execute("UPDATE task_admissions SET report_version_id='another-version'")
    with pytest.raises(AdmissionError) as caught:
        publish(s, token='other' if fence == 'token' else 'claim')
    assert caught.value.code == 'PUBLICATION_FENCED'
    assert not s.yields and len(s.connections) == 1


@pytest.mark.parametrize('published', [True, False])
def test_worker_reconciles_exact_version_after_publication_boundary_failure(
        stack, tmp_path, monkeypatch, published):
    creation, _, (owner, _) = stack
    run = make_run(creation, owner, 'publication-boundary')
    reports = ReportStore(tmp_path / 'reports.sqlite3')
    calls = dict(generate=0, provider=0, publish=0, finish_failure=0)
    lookups = []

    class LocalReportAdapter(R31ReportAdapter):
        # Replace only external generation; publication and lookup use real stores.
        def generate(self, task_id, *, on_generation_started):
            calls['generate'] += 1
            generation = self.store.create_generation(task_id, model='offline', prompt_version='test')
            version = generation['report_version_id']
            on_generation_started(generation['run_id'], version)
            calls['provider'] += 1
            if not published:
                raise RuntimeError('provider result unknown')
            self.store.save_source_snapshot(dict(snapshot_id='snapshot', report_version_id=version,
                task_id=task_id, task_status='completed', source_hash='source', finding_ids=[],
                evidence_ids=[], data_quality_warnings=[], statistic_inputs={}, generated_at='now',
                snapshot_hash='hash'))
            calls['publish'] += 1
            self.store.publish_version(report_version_id=version, title='title', body_markdown='body',
                body_json={}, sections=[], citation_details={})
            return version

        def find_published(self, task_id, *, r31_run_id=''):
            lookups.append((task_id, r31_run_id))
            return super().find_published(task_id, r31_run_id=r31_run_id)

    connect = creation.admission.connect

    class FinishFailure:
        def __init__(self, db):
            self.db = db
        def __getattr__(self, name):
            return getattr(self.db, name)
        def __enter__(self):
            self.db.__enter__()
            return self
        def __exit__(self, *args):
            return self.db.__exit__(*args)
        def execute(self, sql, *args):
            if (sql.startswith("UPDATE task_admissions SET decision='PUBLISHED',updated_at=")
                    and calls['finish_failure'] == 0):
                calls['finish_failure'] += 1
                raise sqlite3.OperationalError('admission post-publication write unavailable')
            return self.db.execute(sql, *args)

    monkeypatch.setattr(creation.admission, 'connect', lambda **kw: FinishFailure(connect(**kw)))
    execution = FakeExecutionAdapter()
    worker = worker_for(creation, execution, LocalReportAdapter(store=reports))
    outcome = worker.run_once()
    binding = creation.get_report_binding(run.id)
    result = creation.get_run_for_worker(run.id)
    assert (result.job_id, binding.r31_run_id) in lookups
    assert calls['generate'] == calls['provider'] == 1
    assert calls['publish'] == calls['finish_failure'] == int(published)
    assert outcome.status == (RunStatus.PUBLISHED if published else RunStatus.INTERRUPTED)
    assert result.status == (RunStatus.PUBLISHED if published else RunStatus.FAILED)
    if published:
        assert result.report_version_id == binding.report_version_id
        assert reports.get_version(binding.report_version_id)['status'] == 'published'
        assert creation.admission.for_task(run.id)['state'] == 'SUCCEEDED'
    else:
        assert outcome.error_code == 'report_generation_result_unknown'
        # Scheduler's existing stopped-execution reconciliation closes the slot.
        assert result.error_code == 'report_generation_failed'
        assert creation.admission.for_task(run.id)['state'] == 'RELEASED'
        assert reports.get_version(binding.report_version_id)['status'] != 'published'
    worker.run_once()
    assert calls['generate'] == calls['provider'] == 1
    assert calls['publish'] == int(published)
    assert execution.pipeline_calls == 1


@pytest.mark.parametrize('fence', ['cancel', 'token', 'version'])
def test_control_changed_during_native_busy_is_rechecked_before_yield(publication, fence):
    s = publication
    s.release = True
    changes = {
        'cancel': "UPDATE task_admissions SET decision='CANCELLED'",
        'token': "UPDATE task_admissions SET execution_token='replacement'",
        'version': "UPDATE task_admissions SET report_version_id='other-version'",
    }
    s.before_release = lambda db: db.execute(changes[fence])
    with writer(s), pytest.raises(AdmissionError) as caught:
        publish(s)
    assert caught.value.code == 'PUBLICATION_FENCED'
    assert len(s.busy) == 1 and not s.yields
    assert len(s.connections) == 2
    assert s.controller.used_ms >= 10 and not s.controller.active
