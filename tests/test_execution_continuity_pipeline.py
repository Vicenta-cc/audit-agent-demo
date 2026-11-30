"""Offline real Pipeline continuity: external responses fixed, durable workflow real."""
from contextlib import closing, contextmanager
import json
import socket
import sqlite3
import subprocess
import threading
import time

import pytest

from test_geographic_runtime_pipeline import confirmed
from test_geographic_runtime_worker import AuditModel, AuthoredCrawler
from test_geographic_runtime_freeze import _adapter, _command
from test_investigation_creation_conversation import creation_stack
from test_ruleset_proposal_presentation import content
from test_unified_draft_configuration import P, prepare, call


@pytest.fixture
def ordinary_confirmed(request, creation_stack, content, monkeypatch):
    from backend.audit_agent.config import settings
    monkeypatch.setattr(settings, 'triage_mode', 'off')
    first, context, manager, _, word, args = prepare(creation_stack, content)
    if getattr(request, 'param', 1) == 2:
        from backend.audit_agent.task_settings import TaskSettingsStore
        task_settings = TaskSettingsStore(creation_stack['resource_db'])
        task_settings.save({'max_total_notes': 2, 'analyze_limit': 2}, task_settings.get()['revision'])
        word = manager.update(word['edit_id'], 1, [{
            'operation': 'upsert_entry',
            'values': {'term': '离线第二词', 'kind': 'variant', 'parent_id': 'main-1'},
        }], **context)
        args['lexicon_ref'] = word['resource_ref']
        assert len(word['search_terms']) == 2
    args['platform'] = 'dy'
    result, _, _ = call(creation_stack, first['session_id'], args)
    assert result['status'] == 'ok', result
    draft = result['data']['draft']
    app = creation_stack['app_service']
    preview = app.get_confirmation_preview(draft['id'], principal=P)
    command = _command({'draft_id': draft['id'], 'revision': draft['current_revision']}).model_copy(
        update={'expected_task_settings_revision': preview.task_settings_revision})
    run = app.confirm_and_queue(command, principal=P)
    adapter = _adapter(creation_stack)
    adapter.ensure_job(run)
    assert not run.confirmed_configuration['execution'].get('geographic_plan')
    return adapter, adapter.verify_run_job(run)


class OrdinaryCrawler:
    def __init__(self, events):
        self.events = events

    def run_search(self, **kwargs):
        from backend.audit_agent.crawler_adapter import CrawlOutput
        self.events.append(('capture', kwargs))
        item = dict(aweme_id='same', title='离线事件记录', desc='精采原文',
                    user_id='offline-author', sec_uid='offline-sec-user', nickname='离线作者',
                    follower_count=1)
        if kwargs.get('checkpoint_callback'):
            kwargs['checkpoint_callback']('fixture', 1)
        if kwargs.get('content_callback'):
            kwargs['content_callback']([item], [])
        return CrawlOutput('dy', [item], [], kwargs['save_root'])


@contextmanager
def creation_writer_lock(store, duration):
    """Independent SQLite connection; no production timeout or fencing disabled."""
    ready, released = threading.Event(), threading.Event()
    errors = []
    def hold():
        try:
            with closing(sqlite3.connect(store.db_path, timeout=5)) as connection, connection:
                connection.execute('BEGIN IMMEDIATE')
                ready.set()
                time.sleep(duration)
        except BaseException as error:
            errors.append(error)
        finally:
            released.set()
    thread = threading.Thread(target=hold, name='continuity-test-writer')
    thread.start()
    assert ready.wait(5), errors
    try:
        yield released
    finally:
        thread.join(duration + 5)
        assert not thread.is_alive()
        assert not errors


def build_workflow(request, creation_stack, tmp_path, monkeypatch, kind, *, lease_timeout=30):
    from backend.audit_agent import pipeline as module, crawler_route
    from backend.audit_agent.auth_state_cipher import AuthStateCipher
    from backend.investigation_creation.worker import InvestigationWorker
    from backend.investigation_creation.adapters import R31ReportAdapter, ProductSessionAdapter
    from backend.reporting.store import ReportStore
    from backend.hermes_runtime.service import HermesInvestigationAgentService
    from backend.investigation.report_query import ReportQueryFacade
    from backend.domain.query_service import DomainQueryService
    from backend.domain.repository import DomainRepository
    adapter, configuration = request.getfixturevalue('confirmed' if kind == 'geographic' else 'ordinary_confirmed')
    for name, value in {
        'data_dir': tmp_path/'data', 'outputs_dir': tmp_path/'outputs',
        'task_resource_lock_dir': tmp_path/'locks', 'crawler_browser_profile_root': tmp_path/'profiles',
        'crawler_camoufox_state_root': tmp_path/'physical', 'request_scheduler_db': tmp_path/'requests.db',
        'crawler_proxy_enabled': False, 'crawler_safety_enabled': True,
        'crawler_direct_degrade_enabled': False, 'crawler_proxy_trial_id': '',
        'crawler_proxy_default_id': '', 'crawler_proxy_pool_ids': (),
        'stream_crawl_analysis': True, 'ocr_enabled': False, 'app_auth_mode': 'disabled',
    }.items():
        monkeypatch.setattr(module.settings, name, value)
    model, events, pipelines = AuditModel(), [], []
    crawler = AuthoredCrawler(events, change=True) if kind == 'geographic' else OrdinaryCrawler(events)
    cipher = AuthStateCipher(key_file=tmp_path/'fixture.key')
    accounts = adapter.crawler_account_store
    for account in accounts.list():
        accounts.save_auth_state(account['id'], cipher.encrypt({'cookies': [], 'origins': []}))
    monkeypatch.setattr(module, 'job_store', adapter.job_store)
    monkeypatch.setattr(module, 'crawler_account_store', accounts)
    monkeypatch.setattr(module, 'auth_state_cipher', cipher)
    monkeypatch.setattr(module, 'QwenClient', lambda: model)
    monkeypatch.setattr(module, 'MediaCrawlerAdapter', lambda: crawler)
    contract = crawler_route.route_contract()
    monkeypatch.setattr(crawler_route, '_run_maintenance_probe', lambda bundle:
        contract.ProbeReceipt('service-direct', 1, 'offline-probe', '203.0.113.9', time.time()))
    def factory(job_id):
        value = module.AuditPipeline(job_id)
        value.ingestion, value.audit_results = adapter.ingestion_store, adapter.audit_result_store
        pipelines.append(value)
        return value
    adapter.pipeline_factory = factory
    report_store = ReportStore(creation_stack['resource_db'])
    session_service = HermesInvestigationAgentService(
        report_facade=ReportQueryFacade(creation_stack['resource_db'], query_service=DomainQueryService(
            repository=DomainRepository(creation_stack['resource_db'], outputs_dir=tmp_path/'outputs'))),
        store=creation_stack['conversation'].store, bind_runtime=False)
    reports = R31ReportAdapter(store=report_store)
    report_calls = []
    generate = reports.generate
    def tracked_generate(*args, **kwargs):
        report_calls.append(args)
        return generate(*args, **kwargs)
    monkeypatch.setattr(reports, 'generate', tracked_generate)
    worker = InvestigationWorker(creation_stack['creation_store'], execution_adapter=adapter,
        report_adapter=reports, session_adapter=ProductSessionAdapter(session_service),
        heartbeat_interval_seconds=.05, lease_timeout_seconds=lease_timeout)
    def forbidden(*args, **kwargs):
        raise AssertionError('offline continuity workflow attempted external network/process')
    monkeypatch.setattr(socket.socket, 'connect', forbidden)
    monkeypatch.setattr(subprocess, 'Popen', forbidden)
    return worker, adapter, crawler, model, events, pipelines, report_calls, report_store


@pytest.mark.parametrize('kind', ['ordinary', 'geographic'])
@pytest.mark.parametrize('duration', [3, 6, 9, (1, 1, 1)], ids=['3s', '6s', '9s', 'intermittent'])
def test_creation_busy_preserves_real_pipeline_and_published_report(
        request, creation_stack, content, tmp_path, monkeypatch, kind, duration):
    worker, adapter, crawler, model, events, pipelines, reports, report_store = build_workflow(
        request, creation_stack, tmp_path, monkeypatch, kind)
    original = crawler.run_search
    beats, lock_releases, busy_errors = [], [], []
    heartbeat = worker.store.heartbeat_attempt
    def observed_heartbeat(*args, **kwargs):
        try:
            owned = heartbeat(*args, **kwargs)
        except sqlite3.OperationalError as error:
            busy_errors.append(error.sqlite_errorcode & 0xff)
            raise
        if owned:
            beats.append(time.monotonic())
        return owned
    monkeypatch.setattr(worker.store, 'heartbeat_attempt', observed_heartbeat)
    claims = []
    def delayed(**kwargs):
        run = worker.store.get_run_for_job(pipelines[0].job_id)
        claims.append((run.id, run.job_id, run.claim_token))
        if len(claims) == 1:
            for pause in duration if isinstance(duration, tuple) else (duration,):
                with creation_writer_lock(worker.store, pause) as released:
                    assert released.wait(pause + 5)
                lock_releases.append(time.monotonic())
                deadline = time.monotonic() + 2
                while not any(beat >= lock_releases[-1] for beat in beats):
                    assert time.monotonic() < deadline, 'same Pipeline heartbeat never recovered'
                    time.sleep(.02)
        return original(**kwargs)
    monkeypatch.setattr(crawler, 'run_search', delayed)
    result = worker.run_once()
    assert result.status.value == 'PUBLISHED', (result.error_code, result.error_message)
    assert len(pipelines) == 1
    assert claims and len(set(claims)) == 1
    assert lock_releases and any(beat >= lock_releases[-1] for beat in beats)
    assert busy_errors and set(busy_errors) == {sqlite3.SQLITE_BUSY}
    assert claims[0][:2] == (result.id, result.job_id)
    assert len(reports) == 1
    audit = adapter.audit_result_store.list_results(job_id=result.job_id)
    assert audit['total'] == 1 and audit['items'][0]['content_key'] == 'same'
    assert adapter.ingestion_store.stats_for_task(result.job_id)['completed_analysis_count'] == 1
    assert len(report_store.get_frontend_report(result.report_version_id)['posts']) == 1
    if kind == 'geographic':
        assert sum(event[0] == 'detail' for event in events) == 1
    else:
        assert sum(event[0] == 'capture' for event in events) == 1
        assert adapter.job_store.get(result.job_id)['crawl_checkpoint_page'] == 1


@pytest.mark.parametrize('kind', ['ordinary', 'geographic'])
@pytest.mark.parametrize('failure', ['deadline', 'replaced_claim'])
def test_unhealthy_execution_stops_before_new_analysis_or_report(
        request, creation_stack, content, tmp_path, monkeypatch, kind, failure):
    worker, adapter, crawler, model, events, pipelines, reports, _ = build_workflow(
        request, creation_stack, tmp_path, monkeypatch, kind,
        lease_timeout=1 if failure == 'deadline' else 30)
    original = crawler.run_search
    injected = []
    def delayed(**kwargs):
        injected.append(True)
        assert len(injected) == 1, 'unhealthy execution must not start another capture'
        if kwargs.get('checkpoint_callback'):
            kwargs['checkpoint_callback']('fixture', 7)
        run = worker.store.get_run_for_job(pipelines[0].job_id)
        if failure == 'deadline':
            with creation_writer_lock(worker.store, 2) as released:
                assert released.wait(7)
        else:
            with worker.store._connect() as connection:
                connection.execute('UPDATE investigation_runs SET claim_token=? WHERE id=?',
                                   ('replacement-test-claim', run.id))
            time.sleep(.15)
        return original(**kwargs)
    monkeypatch.setattr(crawler, 'run_search', delayed)
    result = worker.run_once()
    assert len(injected) == 1 and len(pipelines) == 1
    assert result.status.value != 'PUBLISHED'
    assert not model.calls and not reports
    assert adapter.audit_result_store.list_results(job_id=pipelines[0].job_id)['total'] == 0

    if kind == 'ordinary':
        assert adapter.job_store.get(pipelines[0].job_id)['crawl_checkpoint_page'] == 7


@pytest.mark.parametrize('kind', ['ordinary', 'geographic'])
def test_report_unknown_preserves_completed_audit_and_blocks_automatic_replay(
        request, creation_stack, content, tmp_path, monkeypatch, kind):
    worker, adapter, crawler, model, events, pipelines, _, _ = build_workflow(
        request, creation_stack, tmp_path, monkeypatch, kind)
    calls = []
    def unknown(task_id, *, on_generation_started):
        calls.append(task_id)
        on_generation_started('offline-unknown-generation', 'offline-unknown-version')
        raise RuntimeError('offline report response lost after durable start binding')
    monkeypatch.setattr(worker.report_adapter, 'generate', unknown)
    result = worker.run_once()
    assert result.status.value == 'INTERRUPTED'
    assert result.error_code == 'report_generation_result_unknown'
    assert len(pipelines) == 1 and calls == [result.job_id]
    assert adapter.ingestion_store.stats_for_task(result.job_id)['completed_analysis_count'] == 1
    assert adapter.audit_result_store.list_results(job_id=result.job_id)['total'] == 1
    assert worker.run_once() is None
    with pytest.raises(ValueError, match='不支持自动恢复'):
        worker.store.enqueue_local_resume(result.job_id, action='resume_analysis',
                                         request_key='unknown-must-not-replay')
    assert calls == [result.job_id]


@pytest.mark.parametrize('failure', ['deadline', 'replaced_claim'])
@pytest.mark.parametrize('report_path', ['product_graph', 'provider_graph'])
def test_report_graph_retains_health_across_thread_and_refuses_late_publication(
        request, creation_stack, content, tmp_path, monkeypatch, failure, report_path):
    """Default report is deterministic; also exercise the supported model graph."""
    from concurrent.futures import ThreadPoolExecutor
    from backend.investigation_creation.execution_health import current_health
    from backend.reporting.unified_graph import UnifiedAuditReportGraph
    from backend.reporting.graph import ReportGenerationGraph
    from backend.domain.query_service import DomainQueryService
    from backend.domain.repository import DomainRepository
    from backend.reporting.contracts import ModelStepResult, OutlinePlan

    worker, adapter, _, _, _, pipelines, _, report_store = build_workflow(
        request, creation_stack, tmp_path, monkeypatch, 'ordinary',
        lease_timeout=1 if failure == 'deadline' else 30)
    calls, graph_health = [], []
    caller_thread = threading.get_ident()

    def invalidate():
        health = current_health()
        assert health is graph_health[0] and health is not None
        assert threading.get_ident() != caller_thread
        calls.append(threading.get_ident())
        assert len(calls) == 1, 'lost report execution must not call another node/provider'
        run = worker.store.get_run_for_job(pipelines[0].job_id)
        if failure == 'deadline':
            with creation_writer_lock(worker.store, 2) as released:
                assert released.wait(7)
        else:
            with worker.store._connect() as connection:
                connection.execute('UPDATE investigation_runs SET claim_token=? WHERE id=?',
                                   ('replacement-report-claim', run.id))
            time.sleep(.15)

    if report_path == 'product_graph':
        draft = UnifiedAuditReportGraph._draft_pass_report
        def delayed_draft(graph, state):
            invalidate()
            return draft(graph, state)
        monkeypatch.setattr(UnifiedAuditReportGraph, '_draft_pass_report', delayed_draft)
    else:
        class DelayedModel:
            model = 'offline-continuity-outline'
            prompt_version = 'offline-continuity-v1'

            def generate_structured(self, *, messages, response_model, **kwargs):
                assert response_model is OutlinePlan
                payload = next(json.loads(message['content'].split('输入：\n', 1)[1])
                    for message in reversed(messages) if '输入：\n' in message['content'])
                findings = [item['finding_id'] for item in payload['representative_findings']]
                metrics = [item['metric_key'] for item in payload['statistics']]
                sections = [('overview', '调查概况'), ('case_analysis', '重点内容'),
                            ('synthesis', '综合研判'), ('conclusion', '调查结论')]
                output = response_model.model_validate({
                    'report_title': '离线调查报告', 'executive_summary_focus': '调查范围和已审核材料',
                    'sections': [dict(section_id=kind, section_kind=kind, title=title,
                        purpose='说明本次调查材料与已完成审核', finding_ids=findings[:1],
                        metric_refs=metrics[:1]) for kind, title in sections],
                }).model_dump(mode='json')
                invalidate()
                return ModelStepResult(output=output, model=self.model, usage={'total_tokens': 1})
        def model_graph(**kwargs):
            return ReportGenerationGraph(
                query_service=DomainQueryService(repository=DomainRepository(
                    creation_stack['resource_db'], outputs_dir=tmp_path/'outputs')),
                store=report_store, model_client=DelayedModel(),
                checkpoint_path=tmp_path/'provider-checkpoints.db')
        worker.report_adapter.runtime.graph_factory = model_graph

    factory = worker.report_adapter.runtime.generation_graph
    def threaded_graph(**kwargs):
        graph = factory(**kwargs)
        graph_health.append(graph._execution_health)
        generate = graph.generate
        def in_thread(*args, **options):
            # No copy_context: the graph must carry its captured owner health.
            with ThreadPoolExecutor(max_workers=1) as executor:
                return executor.submit(generate, *args, **options).result()
        graph.generate = in_thread
        return graph
    monkeypatch.setattr(worker.report_adapter.runtime, 'generation_graph', threaded_graph)
    result = worker.run_once()
    assert len(calls) == 1
    assert result.status.value != 'PUBLISHED'
    assert report_store.list_published_versions_for_task(pipelines[0].job_id) == []
    assert adapter.ingestion_store.stats_for_task(pipelines[0].job_id)['completed_analysis_count'] == 1
    assert adapter.audit_result_store.list_results(job_id=pipelines[0].job_id)['total'] == 1


@pytest.mark.parametrize('ordinary_confirmed', [2], indirect=True)
def test_committed_first_page_survives_mid_capture_busy_and_second_page_continues(
        request, creation_stack, content, tmp_path, monkeypatch, ordinary_confirmed):
    """A live ordinary Pipeline keeps page one, then continues after real BUSY."""
    from backend.audit_agent.crawler_adapter import CrawlOutput
    from backend.audit_agent.config import settings
    # Flush each real callback through the production BatchWriter immediately.
    monkeypatch.setattr(settings, 'batch_size', 1)
    worker, adapter, crawler, model, _, pipelines, reports, report_store = build_workflow(
        request, creation_stack, tmp_path, monkeypatch, 'ordinary')
    beats, busy_errors, identities, pages, invocations = [], [], [], [], []
    heartbeat = worker.store.heartbeat_attempt
    def observed_heartbeat(*args, **kwargs):
        try:
            owned = heartbeat(*args, **kwargs)
        except sqlite3.OperationalError as error:
            busy_errors.append(error.sqlite_errorcode & 0xff)
            raise
        if owned:
            beats.append(time.monotonic())
        return owned
    monkeypatch.setattr(worker.store, 'heartbeat_attempt', observed_heartbeat)

    def capture_two_pages(**kwargs):
        invocations.append(True)
        assert len(invocations) == 1
        assert callable(kwargs['content_callback']) and callable(kwargs['checkpoint_callback'])
        job_id = pipelines[0].job_id
        def identity():
            run = worker.store.get_run_for_job(job_id)
            identities.append((run.id, run.job_id, run.claim_token))
        def deliver(page):
            identity()
            item = dict(aweme_id=f'page-{page}', title=f'离线事件记录{page}', desc='精采原文',
                        user_id='offline-author', sec_uid='offline-sec-user', nickname='离线作者',
                        follower_count=1)
            kwargs['checkpoint_callback']('fixture', page)
            kwargs['content_callback']([item], [])
            pages.append((page, adapter.job_store.get(job_id)['crawl_checkpoint_page']))
            return item

        first = deliver(1)
        # Observe real callback -> BatchWriter -> ingestion -> analysis, not seeded rows.
        deadline = time.monotonic() + 10
        while adapter.ingestion_store.stats_for_task(job_id)['completed_analysis_count'] != 1:
            assert time.monotonic() < deadline, 'first callback did not durably complete analysis'
            time.sleep(.02)
        before = adapter.audit_result_store.list_results(job_id=job_id)
        assert before['total'] == 1 and before['items'][0]['content_key'] == 'page-1'
        first_result = before['items'][0]
        memberships, _ = adapter.ingestion_store.validated_selection_for_task(job_id)
        assert len(memberships) == 1 and memberships[0]['content_key'] == 'page-1'
        with creation_writer_lock(worker.store, 6) as released:
            assert released.wait(11)
        released_at = time.monotonic()
        deadline = time.monotonic() + 2
        while not any(beat >= released_at for beat in beats):
            assert time.monotonic() < deadline, 'original heartbeat did not recover mid-capture'
            time.sleep(.02)
        identity()
        assert adapter.job_store.get(job_id)['crawl_checkpoint_page'] == 1
        assert adapter.audit_result_store.list_results(job_id=job_id)['items'] == [first_result]
        second = deliver(2)
        return CrawlOutput('dy', [first, second], [], kwargs['save_root'])

    monkeypatch.setattr(crawler, 'run_search', capture_two_pages)
    result = worker.run_once()
    assert result.status.value == 'PUBLISHED', (result.error_code, result.error_message)
    assert len(invocations) == len(pipelines) == len(reports) == 1
    assert len(identities) == 3 and len(set(identities)) == 1
    assert identities[0][:2] == (result.id, result.job_id)
    assert pages == [(1, 1), (2, 2)]
    assert busy_errors and set(busy_errors) == {sqlite3.SQLITE_BUSY}
    assert adapter.job_store.get(result.job_id)['crawl_checkpoint_page'] == 2
    audit = adapter.audit_result_store.list_results(job_id=result.job_id)
    assert audit['total'] == 2
    assert {item['content_key'] for item in audit['items']} == {'page-1', 'page-2'}
    assert sum('audit_fusion_v4' in prompt for prompt, _ in model.calls) == 2
    assert adapter.ingestion_store.stats_for_task(result.job_id)['completed_analysis_count'] == 2
    assert len(report_store.get_frontend_report(result.report_version_id)['posts']) == 2
