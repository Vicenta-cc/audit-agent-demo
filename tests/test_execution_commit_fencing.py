"""Execution authority must survive until commit, not only the pre-write check."""
import pytest

from backend.investigation_creation.errors import LeaseLostError
from backend.investigation_creation.worker import _LeaseHeartbeat
from tests.test_execution_heartbeat_continuity import store


def test_exited_heartbeat_cannot_authorize_new_work(store):
    with _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30) as lease:
        lease.checkpoint()
    assert not lease._thread.is_alive()
    with pytest.raises(LeaseLostError):
        lease.checkpoint()


def test_exceptional_exit_cannot_authorize_new_work(store):
    lease = _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30)
    lease.__enter__()
    lease.__exit__(RuntimeError, RuntimeError('stopped'), None)
    with pytest.raises(LeaseLostError):
        lease.checkpoint_once()


def test_claim_replaced_while_job_write_waits_rolls_back(store, tmp_path, monkeypatch):
    import sqlite3
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from backend.audit_agent.job_store import JobStore
    from backend.audit_agent.pipeline import AuditPipeline, _GeographicFencedStore
    from tests.test_cleanup_renewal_isolation import independent_writer
    jobs = JobStore(tmp_path / 'jobs.sqlite3')
    jobs.create(job_id='job')
    pipeline = object.__new__(AuditPipeline)
    began = threading.Event()
    connect = jobs._connect
    def traced():
        db = connect()
        db.set_trace_callback(lambda sql: began.set() if sql.startswith('UPDATE jobs') else None)
        return db
    monkeypatch.setattr(jobs, '_connect', traced)
    lease = _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30)
    lease.__enter__()
    try:
        pipeline._execution_health = lease
        fenced = _GeographicFencedStore(jobs, pipeline, {'update'})
        with ThreadPoolExecutor(max_workers=1) as pool:
            with independent_writer(jobs.db_path):
                future = pool.submit(fenced.update, 'job', status='completed')
                assert began.wait(3)
                with sqlite3.connect(store.db_path, timeout=.2) as db:
                    db.execute("UPDATE investigation_runs SET claim_token='new'")
            with pytest.raises(LeaseLostError):
                future.result(timeout=3)
        assert jobs.get('job')['status'] != 'completed'
    finally:
        lease.__exit__(RuntimeError, RuntimeError('test cleanup'), None)


@pytest.mark.parametrize('explicit', [True, False])
def test_target_commit_holds_claim_until_actual_commit(store, tmp_path, explicit):
    import sqlite3
    from backend.investigation_creation.execution_health import FencedConnection
    path = tmp_path / 'target.sqlite3'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE result(value TEXT)')
    observed = []
    with _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30):
        target = sqlite3.connect(path, factory=FencedConnection)
        def trace(sql):
            if sql == 'COMMIT':
                with sqlite3.connect(store.db_path, timeout=0) as contender:
                    try:
                        contender.execute("UPDATE investigation_runs SET claim_token='new'")
                    except sqlite3.OperationalError as error:
                        observed.append(error.sqlite_errorcode)
        target.set_trace_callback(trace)
        try:
            with target:
                target.execute("INSERT INTO result VALUES('old')")
                if explicit:
                    target.commit()
        finally:
            target.close()
    assert observed == [sqlite3.SQLITE_BUSY]
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT value FROM result').fetchall() == [('old',)]


def test_busy_claim_rolls_back_target_with_bounded_wait_and_no_replay(store, tmp_path):
    import sqlite3
    import time
    from backend.investigation_creation.execution_health import FencedConnection
    from tests.test_cleanup_renewal_isolation import independent_writer
    path = tmp_path / 'target.sqlite3'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE result(value TEXT)')
    with _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30):
        target = sqlite3.connect(path, factory=FencedConnection)
        try:
            with independent_writer(store.db_path):
                start = time.monotonic()
                with pytest.raises(sqlite3.OperationalError):
                    with target:
                        target.execute("INSERT INTO result VALUES('old')")
                assert time.monotonic() - start < .5
                assert not target.in_transaction
        finally:
            target.close()
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT * FROM result').fetchall() == []


def test_nested_same_thread_commit_guard_reuses_claim_lock(store):
    from backend.investigation_creation.execution_health import commit_guard
    with _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30) as lease:
        with commit_guard(lease), commit_guard(lease):
            lease.check()


def test_other_task_heartbeat_advances_during_target_write_wait(store, tmp_path, monkeypatch):
    import sqlite3
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from backend.audit_agent.job_store import JobStore
    from backend.audit_agent.pipeline import AuditPipeline, _GeographicFencedStore
    from tests.test_cleanup_renewal_isolation import independent_writer
    from tests.test_execution_heartbeat_continuity import until
    jobs = JobStore(tmp_path / 'jobs.sqlite3')
    jobs.create(job_id='job')
    with sqlite3.connect(store.db_path) as db:
        db.execute("INSERT INTO investigation_runs VALUES('other','other-claim','RUNNING','','')")
    began = threading.Event()
    original = jobs._connect
    def connect():
        connection = original()
        connection.set_trace_callback(lambda sql: began.set() if sql.startswith('UPDATE jobs') else None)
        return connection
    monkeypatch.setattr(jobs, '_connect', connect)
    with _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30) as lease:
        with _LeaseHeartbeat(store, 'other', 'other-claim', interval_seconds=.05) as other:
            pipeline = object.__new__(AuditPipeline)
            pipeline._execution_health = lease
            fenced = _GeographicFencedStore(jobs, pipeline, {'update'})
            with ThreadPoolExecutor(max_workers=1) as pool:
                with independent_writer(jobs.db_path):
                    future = pool.submit(fenced.update, 'job', status='completed')
                    assert began.wait(3)
                    before = store.heartbeat_receipt('other', 'other-claim')
                    until(lambda: store.heartbeat_receipt('other', 'other-claim') != before)
                    other.check()
                future.result(timeout=3)
    assert jobs.get('job')['status'] == 'completed'


def test_remote_asr_retry_rechecks_execution(store, tmp_path, monkeypatch):
    import sqlite3
    import requests
    from backend.audit_agent.remote_inference import RemoteInferenceClient
    audio = tmp_path / 'audio.wav'
    audio.write_bytes(b'offline')
    calls = []
    lease = _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30)
    lease.__enter__()
    try:
        client = RemoteInferenceClient()
        client.asr_request_retries = 1
        monkeypatch.setattr(client, '_wait_before_asr_retry', lambda _: None)
        def post(*args, **kwargs):
            calls.append(True)
            with sqlite3.connect(store.db_path) as db:
                db.execute("UPDATE investigation_runs SET claim_token='new'")
            raise requests.Timeout('offline injected timeout')
        monkeypatch.setattr(requests, 'post', post)
        with pytest.raises(LeaseLostError):
            client._post_audio_with_retry('/asr', audio, 'offline')
        assert calls == [True]
    finally:
        lease.__exit__(RuntimeError, RuntimeError('test cleanup'), None)


@pytest.mark.parametrize('failure', ['expired', 'stopped'])
def test_stale_execution_rolls_back_prepared_target_transaction(store, tmp_path, failure):
    import sqlite3
    import time
    from backend.investigation_creation.execution_health import FencedConnection
    path = tmp_path / 'target.sqlite3'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE result(value TEXT)')
    lease = _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30)
    lease.__enter__()
    target = sqlite3.connect(path, factory=FencedConnection)
    try:
        with pytest.raises(LeaseLostError):
            with target:
                target.execute("INSERT INTO result VALUES('old')")
                if failure == 'expired':
                    lease._deadline = time.monotonic() - 1
                else:
                    lease._stop.set()
        assert not target.in_transaction
    finally:
        target.close()
        lease.__exit__(RuntimeError, RuntimeError('test cleanup'), None)
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT * FROM result').fetchall() == []


def test_report_real_commit_excludes_claim_replacement(store, tmp_path, monkeypatch):
    import sqlite3
    from backend.audit_agent.config import settings
    from backend.reporting.store import ReportStore
    monkeypatch.setattr(settings, 'app_auth_mode', 'disabled')
    reports = ReportStore(tmp_path / 'reports.sqlite3')
    generation = reports.create_generation('job', model='offline', prompt_version='test')
    version = generation['report_version_id']
    reports.save_source_snapshot(dict(snapshot_id='snapshot', report_version_id=version,
        task_id='job', task_status='completed', source_hash='source', finding_ids=[],
        evidence_ids=[], data_quality_warnings=[], statistic_inputs={},
        generated_at='2026-11-24T00:00:00+00:00', snapshot_hash='snapshot'))
    blocked = []
    original = reports._connect
    def connect():
        db = original()
        def trace(sql):
            if sql == 'COMMIT':
                with sqlite3.connect(store.db_path, timeout=0) as contender:
                    try:
                        contender.execute("UPDATE investigation_runs SET claim_token='new'")
                    except sqlite3.OperationalError as error:
                        blocked.append(error.sqlite_errorcode)
        db.set_trace_callback(trace)
        return db
    monkeypatch.setattr(reports, '_connect', connect)
    with _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30):
        reports.publish_version(report_version_id=version, title='offline',
            body_markdown='', body_json={}, sections=[], citation_details={})
    assert blocked == [sqlite3.SQLITE_BUSY]
    assert reports.get_version(version)['status'] == 'published'


def test_replaced_claim_cannot_publish_result_file(store, tmp_path):
    import sqlite3
    from backend.audit_agent.pipeline import AuditPipeline
    target = tmp_path / 'result.json'
    target.write_text('previous')
    lease = _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30)
    lease.__enter__()
    try:
        pipeline = object.__new__(AuditPipeline)
        pipeline._execution_health = lease
        with sqlite3.connect(store.db_path) as db:
            db.execute("UPDATE investigation_runs SET claim_token='new'")
        with pytest.raises(LeaseLostError):
            pipeline._write_execution_json(target, {'value': 'stale'})
        assert target.read_text() == 'previous'
        assert list(tmp_path.glob('tmp*')) == []
    finally:
        lease.__exit__(RuntimeError, RuntimeError('test cleanup'), None)


def test_remote_vlm_image_download_is_fenced_after_exit(store, monkeypatch):
    from types import SimpleNamespace
    import requests
    from backend.audit_agent.qwen_client import QwenClient
    from backend.audit_agent.config import settings
    monkeypatch.setattr(settings, 'use_remote_vlm', True)
    monkeypatch.setattr(settings, 'crawler_proxy_enabled', False)
    with _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30) as lease:
        client = object.__new__(QwenClient)
        client._execution_health = lease
        client.remote = SimpleNamespace(enabled=True)
    monkeypatch.setattr(requests, 'get', lambda *a, **kw: pytest.fail('stopped execution downloaded image'))
    with pytest.raises(LeaseLostError):
        client.analyze_image('https://offline.invalid/image.jpg', 'offline')


@pytest.mark.parametrize('geographic', [False, True])
def test_replaced_claim_raw_publish_preserves_existing_file(store, tmp_path, monkeypatch, geographic):
    import json
    import sqlite3
    from backend.audit_agent.ingestion import IngestionStore
    from backend.audit_agent.pipeline import AuditPipeline, _GeographicFencedStore
    from backend.investigation_creation import execution_health
    ingestion = IngestionStore(tmp_path / 'ingestion.sqlite3')
    raw = tmp_path / 'raw'
    first = tmp_path / 'first.json'
    payload = dict(task_id='job', platform='dy', items=[dict(aweme_id='one', desc='original')])
    first.write_text(json.dumps(payload))
    ingestion.ingest_batch(first, raw)
    target = raw / 'dy_one.json'
    before = target.read_bytes()
    with sqlite3.connect(ingestion.db_path) as db:
        db.execute("UPDATE contents SET collection_status='incomplete'")
    second = tmp_path / 'second.json'
    second.write_text(json.dumps({**payload, 'items': [dict(aweme_id='one', desc='stale')]}))
    original = execution_health.publish_json
    def replace_claim_then_publish(*args, **kwargs):
        with sqlite3.connect(store.db_path) as db:
            db.execute("UPDATE investigation_runs SET claim_token='new'")
        return original(*args, **kwargs)
    monkeypatch.setattr(execution_health, 'publish_json', replace_claim_then_publish)
    lease = _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30)
    lease.__enter__()
    try:
        pipeline = object.__new__(AuditPipeline)
        pipeline._execution_health = lease
        pipeline._geographic_entry = geographic
        if geographic:
            pipeline._geographic_lease_guard = lambda: pytest.fail('Run lock acquired before target writes')
        fenced = _GeographicFencedStore(ingestion, pipeline, {'ingest_batch'})
        with pytest.raises(LeaseLostError):
            fenced.ingest_batch(second, raw)
        assert target.read_bytes() == before
        assert list(raw.iterdir()) == [target]
        with sqlite3.connect(ingestion.db_path) as db:
            assert db.execute('SELECT count(*) FROM ingest_batches WHERE batch_path=?',
                              (str(second.resolve()),)).fetchone()[0] == 0
    finally:
        lease.__exit__(RuntimeError, RuntimeError('test cleanup'), None)


def test_busy_claim_rolls_back_ingestion_without_changing_complete_evidence(store, tmp_path):
    import json
    import sqlite3
    from backend.audit_agent.ingestion import IngestionStore
    from tests.test_cleanup_renewal_isolation import independent_writer
    ingestion = IngestionStore(tmp_path / 'ingestion.sqlite3')
    raw = tmp_path / 'raw'
    payload = dict(task_id='job', platform='dy', items=[dict(aweme_id='one', desc='original')])
    first = tmp_path / 'first.json'
    first.write_text(json.dumps(payload))
    ingestion.ingest_batch(first, raw)
    target = raw / 'dy_one.json'
    before = target.read_bytes()
    second = tmp_path / 'second.json'
    second.write_text(json.dumps({**payload, 'items': [dict(aweme_id='one', desc='different')]}))
    with _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30):
        with independent_writer(store.db_path):
            with pytest.raises(sqlite3.OperationalError):
                ingestion.ingest_batch(second, raw)
        assert target.read_bytes() == before
        with sqlite3.connect(ingestion.db_path) as db:
            assert db.execute('SELECT count(*) FROM ingest_batches WHERE batch_path=?',
                              (str(second.resolve()),)).fetchone()[0] == 0
            assert db.execute('SELECT collection_status FROM contents').fetchone()[0] == 'complete'


def test_old_batch_writer_cannot_overwrite_new_owners_same_batch_number(store, tmp_path):
    import sqlite3
    from backend.audit_agent.ingestion import BatchWriter
    old = _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30)
    old.__enter__()
    try:
        writer = BatchWriter(job_id='job', platform='dy', keyword='offline', root=tmp_path, batch_size=10)
        assert writer.add([dict(aweme_id='one', desc='old')], []) == []
        with sqlite3.connect(store.db_path) as db:
            db.execute("UPDATE investigation_runs SET claim_token='new'")
        with _LeaseHeartbeat(store, 'run', 'new', interval_seconds=30):
            replacement = BatchWriter(job_id='job', platform='dy', keyword='offline', root=tmp_path, batch_size=1)
            paths = replacement.add([dict(aweme_id='one', desc='new')], [])
            assert paths[0].name == 'batch_000001.json'
            before = paths[0].read_bytes()
            with pytest.raises(LeaseLostError):
                writer.flush_due(force=True)
            assert paths[0].read_bytes() == before
            assert list(writer.batch_dir.iterdir()) == paths
    finally:
        old.__exit__(RuntimeError, RuntimeError('test cleanup'), None)


@pytest.mark.parametrize('kind', ['evidence', 'asr'])
def test_replaced_claim_cannot_overwrite_reusable_pipeline_file(store, tmp_path, monkeypatch, kind):
    import sqlite3
    from backend.audit_agent.pipeline import AuditPipeline
    from backend.audit_agent.config import settings
    monkeypatch.setattr(settings, 'outputs_dir', tmp_path)
    pipeline = object.__new__(AuditPipeline)
    pipeline.job_id = 'job'
    target = tmp_path / 'job' / 'assets' / 'note' / ('evidence_index.json' if kind == 'evidence' else 'asr.json')
    target.parent.mkdir(parents=True)
    target.write_text('previous')
    lease = _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30)
    lease.__enter__()
    try:
        pipeline._execution_health = lease
        with sqlite3.connect(store.db_path) as db:
            db.execute("UPDATE investigation_runs SET claim_token='new'")
        with pytest.raises(LeaseLostError):
            if kind == 'evidence':
                pipeline._write_evidence_index('note', {'stale': True})
            else:
                pipeline._persist_asr_raw({'raw': {'stale': True}}, target, tmp_path / 'job')
        assert target.read_text() == 'previous'
        assert list(target.parent.iterdir()) == [target]
    finally:
        lease.__exit__(RuntimeError, RuntimeError('test cleanup'), None)


def test_report_node_state_writes_capture_health_in_background_thread(store):
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace
    from backend.reporting.graph import ReportGenerationGraph
    from backend.investigation_creation.execution_health import current_health
    captured = []
    with _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30) as lease:
        graph = object.__new__(ReportGenerationGraph)
        graph._execution_health = lease
        def write(*args, **kwargs):
            captured.append(current_health())
        graph.store = SimpleNamespace(update_run=write, record_run_event=write)
        node = graph._wrap_node('offline', lambda _: {'ok': True})
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(node, {'run_id': 'report'}).result()['ok']
        assert len(captured) == 3
        assert all(health is lease for health in captured)


def test_short_independent_claim_writer_commits_same_prepared_target_once(store, tmp_path):
    import sqlite3
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor
    from backend.investigation_creation.execution_health import FencedConnection, health_context
    from tests.test_cleanup_renewal_isolation import independent_writer
    path = tmp_path / 'target.sqlite3'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE result(value TEXT)')
    prepared = threading.Event()
    statements = []
    with _LeaseHeartbeat(store, 'run', 'claim', interval_seconds=30) as lease:
        def write():
            with health_context(lease):
                db = sqlite3.connect(path, factory=FencedConnection)
                db.set_trace_callback(statements.append)
                try:
                    with db:
                        db.execute("INSERT INTO result VALUES('once')")
                        prepared.set()
                finally:
                    db.close()
        with ThreadPoolExecutor(max_workers=1) as pool:
            with independent_writer(store.db_path):
                future = pool.submit(write)
                assert prepared.wait(3)
                time.sleep(.05)
                assert not future.done()
            future.result(timeout=3)
    assert sum(sql.startswith('INSERT') for sql in statements) == 1
    assert statements.count('COMMIT') == 1
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT value FROM result').fetchall() == [('once',)]
