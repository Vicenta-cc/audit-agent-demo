"""Real child launch/handshake/drain and real Worker/report, offline responses."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

import pytest

from test_geographic_runtime_freeze import _adapter, _command
from test_unified_draft_configuration import P, prepare, call

@pytest.fixture
def ordinary_confirmed(creation_stack, content, monkeypatch):
    from backend.application_auth.store import AuthStore
    from backend.audit_agent.config import settings
    from backend.task_admission.store import AdmissionStore
    store = creation_stack['creation_store']
    monkeypatch.setattr(settings, 'app_auth_mode', 'required')
    monkeypatch.setattr(settings, 'app_auth_db', store.db_path)
    auth = AuthStore(store.db_path, activation_mode='created_at')
    user = auth.create_user(username='wait-continuity', password='Offline-Only-593!',
                            role='admin', activation_mode='created_at')
    with sqlite3.connect(store.db_path) as db:
        db.execute('UPDATE app_users SET id=? WHERE id=?', (P.id, user['id']))
    accounts = creation_stack['app_service'].resource_service.crawler_account_store
    for account in accounts.list():
        if account['platform'] == 'dy':
            auth.register_crawler_account(account['id'], P.id)
    store.admission = AdmissionStore(store.db_path, auth_db=store.db_path,
        account_db=creation_stack['resource_db'], enabled=True)
    monkeypatch.setattr(settings, 'triage_mode', 'select')
    monkeypatch.setattr(settings, 'use_remote_vlm', False)
    monkeypatch.setattr(settings, 'dashscope_api_key', 'offline-test-key')
    from backend.audit_agent.task_settings import TaskSettingsStore
    task_settings = TaskSettingsStore(creation_stack['resource_db'])
    task_settings.save({'max_total_notes': 2, 'analyze_limit': 2}, task_settings.get()['revision'])
    first, context, manager, _, word, args = prepare(creation_stack, content)
    word = manager.update(word['edit_id'], 1, [{'operation': 'upsert_entry',
        'values': {'term': '离线第二词', 'kind': 'variant', 'parent_id': 'main-1'}}], **context)
    args.update(platform='dy', lexicon_ref=word['resource_ref'])
    result, _, _ = call(creation_stack, first['session_id'], args)
    assert result['status'] == 'ok'
    draft = result['data']['draft']
    app = creation_stack['app_service']
    preview = app.get_confirmation_preview(draft['id'], principal=P)
    run = app.confirm_and_queue(_command({'draft_id': draft['id'],
        'revision': draft['current_revision']}).model_copy(
            update={'expected_task_settings_revision': preview.task_settings_revision}), principal=P)
    adapter = _adapter(creation_stack)
    adapter.creation_store = store
    adapter.ensure_job(run)
    return adapter, adapter.verify_run_job(run)

from test_execution_continuity_pipeline import build_workflow
from test_investigation_creation_conversation import creation_stack
from test_ruleset_proposal_presentation import content


CHILD = Path(__file__).with_name('startup_protocol_child.py').resolve()
REAL_POPEN = subprocess.Popen


def install_real_child(request, creation_stack, tmp_path, monkeypatch, scenario='normal', kind='ordinary', *, process_validator=None, read_options=None, detail_subdirectory=None, process_observer=None):
    from backend.audit_agent import pipeline as module, crawler_route
    from backend.audit_agent.crawler_adapter import MediaCrawlerAdapter
    from backend.audit_agent.crawler_read_operation import current_read_operation
    from backend.audit_agent.triage import CandidateScore
    workflow = build_workflow(request, creation_stack, tmp_path, monkeypatch, kind, lease_timeout=120)
    worker, adapter, crawler, model, events, pipelines, reports, report_store = workflow
    monkeypatch.setattr(module.settings, 'app_auth_mode', 'required')
    monkeypatch.setattr(module.settings, 'triage_mode', 'select')
    if scenario != 'normal':
        from backend.audit_agent.collection_wait import CollectionWaitController
        initialize_wait = CollectionWaitController.__init__
        def bounded_wait(controller, *a, **kw):
            # Scale the existing wait budget, never release or bypass recovery.
            kw['limit_ms'] = 3000
            initialize_wait(controller, *a, **kw)
        monkeypatch.setattr(CollectionWaitController, '__init__', bounded_wait)
    if kind == 'ordinary':
        monkeypatch.setattr(module.TriageEngine, 'score',
            lambda self, key, rank, *a, **kw: CandidateScore(key, rank, 300, 'strong', 'offline score'))
    import backend.audit_agent.auth_state_cipher as cipher_module
    monkeypatch.setattr(cipher_module, 'auth_state_cipher', module.auth_state_cipher)
    actual = MediaCrawlerAdapter(Path(os.environ['MEDIACRAWLER_DIR']), adapter.crawler_account_store)
    crawler.account_store = adapter.crawler_account_store
    crawler.media_crawler_dir = actual.media_crawler_dir
    children, reads = [], []
    def launch(command, *a, **kw):
        assert isinstance(command, list)
        extra_allowed = process_validator(command, kw) if process_validator is not None else False
        assert extra_allowed or command[0] in ('ps', '/bin/ps') or command[:2] == [sys.executable, str(CHILD)], command
        child = REAL_POPEN(command, *a, **kw)
        if process_observer is not None:
            process_observer(command, child)
        if command[:2] == [sys.executable, str(CHILD)]:
            children.append(child)
        return child
    monkeypatch.setattr(subprocess, 'Popen', launch)
    def read(phase, kw, key=''):
        op = current_read_operation()
        assert op is not None
        reads.append((phase, kw.get('keyword', kw.get('source_keyword', '')), op.identity.attempt_id))
        save_root = Path(kw['save_root'])
        if phase == 'detail' and detail_subdirectory:
            save_root = save_root / detail_subdirectory
        command = [sys.executable, str(CHILD), '--save_data_path', str(save_root),
            '--phase', phase, '--keyword', reads[-1][1], '--content-id', key]
        if read_options is not None:
            command += read_options(phase, kw, key)
        if kw.get('geographic_continuation'):
            command += ['--geographic-options', json.dumps(kw['geographic_continuation'])]
        if len(reads) == 3 and scenario in {'ack_expired', 'reply_lost', 'drain_failed'}:
            # Real child waits until the actual issued ticket expires.
            command += ['--delay-ack', '1.1']
        if len(reads) == 3 and scenario == 'unknown':
            command += ['--omit-result']
        output = actual._run_command(command=command, save_root=save_root, platform='dy',
            max_notes=10 if phase == 'search' else 1, progress_callback=None, content_callback=None,
            stop_checker=kw.get('stop_checker'), auth_state=kw.get('auth_state'),
            account_id=kw['account_id'], route_context=kw['route_context'])
        if kw.get('geographic_continuation'):
            from backend.audit_agent.geographic_capture_state import read_continuation_receipt
            output.continuation = read_continuation_receipt(kw['save_root'], kw['geographic_continuation'])
        return output
    monkeypatch.setattr(crawler, 'run_search', lambda **kw: read('search', kw))
    monkeypatch.setattr(crawler, 'run_detail', lambda platform='dy', key=None, **kw:
        read('detail', kw, key or kw.get('content_id', '')), raising=False)
    issue = crawler_route.RouteOperationStore.issue
    issued = []
    def issue_ticket(store, operation):
        from dataclasses import replace
        if len(issued) == 2 and scenario in {'ack_expired', 'initialize_expired', 'handoff_expired', 'reply_lost', 'drain_failed', 'prepare_delayed'}:
            operation = replace(operation, expires_at=time.time() + .8)
        result = issue(store, operation)
        issued.append(operation)
        if len(issued) == 3 and scenario == 'cancelled':
            adapter.job_store.update_control(pipelines[-1].job_id, crawl_stop_requested=True)
        if len(issued) == 3 and scenario == 'claim_lost':
            run = worker.store.get_run_for_job(pipelines[-1].job_id)
            with worker.store._connect() as db:
                db.execute('UPDATE investigation_runs SET claim_token=? WHERE id=?',
                    ('replaced-offline-claim', run.id))
        return result
    monkeypatch.setattr(crawler_route.RouteOperationStore, 'issue', issue_ticket)
    if scenario == 'prepare_delayed':
        from backend.audit_agent.collection_recovery_store import CollectionRecoveryStore
        prepare = CollectionRecoveryStore.prepare
        def delayed_prepare(store, *a, **kw):
            result = prepare(store, *a, **kw)
            if len(issued) == 2:
                time.sleep(1.0)  # prepare delay precedes fresh issue under V2
            return result
        monkeypatch.setattr(CollectionRecoveryStore, 'prepare', delayed_prepare)
    if scenario == 'reply_lost':
        write = os.write
        def discard_rejection(fd, payload):
            if payload.startswith(b'{"startup_rejection":'):
                return len(payload)  # Deliberate transport loss after the real refusal.
            return write(fd, payload)
        monkeypatch.setattr(os, 'write', discard_rejection)
    if scenario == 'drain_failed':
        from backend.audit_agent.crawler_child_outputs import ChildOutputSpool
        sync = ChildOutputSpool.sync_final
        def failed_drain(spool):
            sync(spool)
            if len(reads) == 3:
                raise RuntimeError('offline final drain confirmation unavailable')
        monkeypatch.setattr(ChildOutputSpool, 'sync_final', failed_drain)
    if scenario == 'initialize_expired':
        import backend.audit_agent.crawler_request_authority as authority_module
        ticket = authority_module.parent_authority_ticket
        def delayed_ticket(bundle, *a, **kw):
            if len(issued) == 3:
                remaining = issued[-1].expires_at - time.time()
                time.sleep(max(0, remaining) + .03)
            return ticket(bundle, *a, **kw)
        monkeypatch.setattr(authority_module, 'parent_authority_ticket', delayed_ticket)
    if scenario == 'handoff_expired':
        import backend.task_admission.execution as execution
        original_launch = execution.launch_crawler
        def delayed_launch(*a, **kw):
            if len(issued) == 3:
                time.sleep(max(0, issued[-1].expires_at - time.time()) + .03)
            return original_launch(*a, **kw)
        monkeypatch.setattr(execution, 'launch_crawler', delayed_launch)
    if scenario in {'launch_busy', 'launch_busy_exhaust', 'committed_before_popen', 'commit_lost'}:
        from backend.task_admission.store import AdmissionStore
        original_collection_launch = AdmissionStore.collection_launch
        injected = []
        def collection_launch(store, *args, **kwargs):
            if len(issued) != 3 or injected:
                return original_collection_launch(store, *args, **kwargs)
            injected.append(True)
            if scenario == 'launch_busy_exhaust':
                with sqlite3.connect(store.db_path) as blocker:
                    blocker.execute('BEGIN IMMEDIATE')
                    return original_collection_launch(store, *args, **kwargs)
            if scenario == 'launch_busy':
                import threading
                from backend.investigation_creation.execution_health import current_health
                controller = current_health().collection_wait_controller
                before_used = controller.used_ms
                ready, saw_busy, release = threading.Event(), threading.Event(), threading.Event()
                errors = []
                def hold_writer():
                    try:
                        with sqlite3.connect(store.db_path) as blocker:
                            blocker.execute('BEGIN IMMEDIATE')
                            ready.set()
                            assert saw_busy.wait(5), 'no native BUSY observed'
                            blocker.rollback()
                            release.set()
                    except BaseException as error:
                        errors.append(error)
                thread = threading.Thread(target=hold_writer)
                thread.start()
                assert ready.wait(5)
                connect = store.connect
                class ObservedConnection:
                    def __init__(self, raw):
                        self.raw = raw
                    def __getattr__(self, name):
                        return getattr(self.raw, name)
                    def execute(self, sql, *values):
                        try:
                            return self.raw.execute(sql, *values)
                        except sqlite3.OperationalError as error:
                            if (sql == 'BEGIN IMMEDIATE'
                                    and getattr(error, 'sqlite_errorcode', None) == sqlite3.SQLITE_BUSY):
                                saw_busy.set()
                            raise
                try:
                    with monkeypatch.context() as patch:
                        patch.setattr(store, 'connect', lambda **kw: ObservedConnection(connect(**kw)))
                        result = original_collection_launch(store, *args, **kwargs)
                    assert release.is_set() and saw_busy.is_set()
                    assert current_health().collection_wait_controller is controller
                    assert controller.used_ms >= before_used and controller.limit_ms == 3000
                    return result
                finally:
                    saw_busy.set()
                    thread.join(5)
                    assert not thread.is_alive() and not errors
            result = original_collection_launch(store, *args, **kwargs)
            if scenario == 'commit_lost':
                raise sqlite3.OperationalError('actual commit succeeded but response was lost')
            raise RuntimeError('committed launch interrupted before Popen')
        monkeypatch.setattr(AdmissionStore, 'collection_launch', collection_launch)
    return workflow, reads, children


@pytest.mark.parametrize('scenario', ['normal', 'prepare_delayed', 'ack_expired', 'initialize_expired', 'handoff_expired', 'launch_busy'])
def test_real_startup_recovers_to_unique_report(request, creation_stack, content,
        tmp_path, monkeypatch, ordinary_confirmed, scenario):
    workflow, reads, children = install_real_child(request, creation_stack, tmp_path, monkeypatch, scenario)
    worker, adapter, crawler, model, events, pipelines, reports, report_store = workflow
    result = worker.run_once()
    assert result.status.value == 'PUBLISHED', (result.error_code, result.error_message,
        [log['message'] for log in adapter.job_store.get(result.job_id)['logs']][-15:])
    assert children and all(child.poll() is not None for child in children)
    assert all(child.pid != os.getpid() for child in children)
    assert len(reports) == 1
    assert len(report_store.get_frontend_report(result.report_version_id)['posts']) == 2
    assert adapter.ingestion_store.stats_for_task(result.job_id)['completed_analysis_count'] == 2
    with sqlite3.connect(worker.store.db_path) as db:
        state = json.loads(db.execute('SELECT state FROM collection_recovery_runs WHERE run_id=?',
            (result.id,)).fetchone()[0])
    attempts = list(state['attempts'].values())
    assert all(attempt['status'] == 'settled' for attempt in attempts)
    not_started = [a for a in attempts if a.get('outcome') == 'not_started']
    assert len(not_started) == 0
    assert all('read_result' not in a for a in not_started)
    if scenario == 'launch_busy':
        assert len(pipelines) == 1  # Same invocation and SQL retry, unchanged budget.
    failed = [a for a in attempts if a.get('read_result', {}).get('receipt', {}).get('status') == 'failed']
    assert len(failed) == int(scenario not in {'normal', 'prepare_delayed', 'launch_busy'})
    assert all(a['read_result']['receipt']['kind'] == 'startup_rejected' for a in failed)
    if failed:
        proof = failed[0]['read_result']['receipt']['startup_rejection']
        assert proof['stage'] == ('authority_initialize' if scenario == 'initialize_expired' else 'route_ack')
        assert proof['child']['pid'] in {p.pid for p in children}
    consumed = set()
    for path in tmp_path.rglob('*stdout.log'):
        for line in path.read_text().splitlines():
            if line.startswith('OFFLINE_REQUEST_CONSUMED '):
                consumed.add(json.loads(line.split(' ', 1)[1])['identity']['attempt_id'])
    successful = {key for key, a in state['attempts'].items()
        if a.get('read_result', {}).get('receipt', {}).get('status') == 'success'}
    assert consumed == successful and len(consumed) == 4
    assert len(children) == 4 + len(failed)
    assert len({word for phase, word, _ in reads if phase == 'search'}) == 2
    assert all(not adapter.crawler_account_store.pending_account_operations(a['id'])
               for a in adapter.crawler_account_store.list())


@pytest.mark.parametrize('scenario', ['unknown', 'reply_lost', 'drain_failed', 'committed_before_popen', 'commit_lost'])
def test_real_startup_missing_proof_never_replays(request, creation_stack, content,
        tmp_path, monkeypatch, ordinary_confirmed, scenario):
    workflow, reads, children = install_real_child(request, creation_stack, tmp_path, monkeypatch, scenario)
    worker, adapter, crawler, model, events, pipelines, reports, report_store = workflow
    result = worker.run_once()
    assert result.status.value == 'INTERRUPTED'
    assert not reports
    expected_children = 2 if scenario in {'committed_before_popen', 'commit_lost'} else 3
    assert len(children) == expected_children and all(child.poll() is not None for child in children)
    with sqlite3.connect(worker.store.db_path) as db:
        state = json.loads(db.execute('SELECT state FROM collection_recovery_runs WHERE run_id=?',
            (result.id,)).fetchone()[0])
    pending = [(key, a) for key, a in state['attempts'].items() if a['status'] != 'settled']
    assert len(pending) == 1
    assert pending[0][0] == reads[-1][2]
    assert pending[0][1].get('outcome') != 'not_started'
    assert worker.run_once() is None
    assert len(children) == expected_children


@pytest.mark.parametrize('scenario', ['cancelled', 'claim_lost'])
def test_real_startup_control_fence_prevents_next_child(request, creation_stack, content,
        tmp_path, monkeypatch, ordinary_confirmed, scenario):
    workflow, reads, children = install_real_child(request, creation_stack, tmp_path, monkeypatch, scenario)
    worker, adapter, crawler, model, events, pipelines, reports, report_store = workflow
    result = worker.run_once()
    assert result.status.value != 'PUBLISHED'
    assert not reports
    assert len(children) == len(reads) == 2
    assert all(child.poll() is not None for child in children)


def test_real_startup_persistent_launch_busy_exhausts_without_replay(request, creation_stack, content,
        tmp_path, monkeypatch, ordinary_confirmed):
    workflow, reads, children = install_real_child(request, creation_stack, tmp_path, monkeypatch, 'launch_busy_exhaust')
    worker, adapter, crawler, model, events, pipelines, reports, report_store = workflow
    result = worker.run_once()
    assert result.status.value == 'INTERRUPTED'
    assert result.error_code == 'collection_recovery_wait_budget_exhausted'
    assert not reports and len(children) == 2 and len(reads) == 3
    assert all(child.poll() is not None for child in children)
    with sqlite3.connect(worker.store.db_path) as db:
        state = json.loads(db.execute('SELECT state FROM collection_recovery_runs WHERE run_id=?',
            (result.id,)).fetchone()[0])
    pending = [(key, a) for key, a in state['attempts'].items() if a['status'] != 'settled']
    assert len(pending) == 1 and pending[0][0] == reads[-1][2]
    assert pending[0][1].get('outcome') != 'not_started'
    assert worker.run_once() is None and len(children) == 2
