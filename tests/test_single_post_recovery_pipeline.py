"""Offline single-post entry: real confirmation, admission, Worker, factory and READ ledger."""
from contextlib import contextmanager
from dataclasses import asdict
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.audit_agent import pipeline as pipeline_module
from backend.audit_agent.collection_recovery_store import CollectionRecoveryStore
from backend.audit_agent.crawler_adapter import CrawlOutput
from backend.audit_agent.crawler_read_operation import current_read_operation, CrawlerReadError
from backend.audit_agent.ingestion import AuditResultStore, IngestionStore
from backend.investigation_creation.contracts import InvestigationTaskParameters
from backend.investigation_creation.worker import InvestigationWorker, _LeaseHeartbeat
from backend.task_admission.execution import execution_context
from backend.task_admission.store import AdmissionStore
from test_investigation_creation_conversation import creation_stack
from test_ruleset_proposal_presentation import content
from test_single_post_freezing import freeze_stack, detail_draft, A
from test_temporary_ruleset_execution import adapter, command
from test_unified_draft_configuration import P
from test_on_demand_accounts import pool_setup


@pytest.fixture
def single_post(freeze_stack, pool_setup, content, tmp_path, monkeypatch):
    stack, pool = freeze_stack, pool_setup
    accounts = stack['app_service'].resource_service.crawler_account_store
    user = pool.auth.create_user(username='single-post-owner', password='offline test password', activation_mode='created_at')
    with pool.auth._connect() as db:
        db.execute('UPDATE app_users SET id=? WHERE id=?', (P.id, user['id']))
    ids = [account['id'] for account in accounts.available_accounts('dy')]
    for name in ('backup-B', 'backup-C'):
        ids.append(accounts.create(platform='dy', display_name=name)['id'])
    for ident in ids:
        accounts.save_douyin_auth_state(ident, pool.pool.cipher.encrypt({'cookies': []}), 'identity-' + ident)
        with accounts._connect() as db:
            db.execute("UPDATE crawler_accounts SET profile_engine='camoufox',profile_generation=?,auth_source_generation=? WHERE id=?",
                       ('gen-' + ident, 'gen-' + ident, ident))
        pool.auth.register_crawler_account(ident, P.id)
    store = stack['creation_store']
    store.admission = AdmissionStore(store.db_path, auth_db=pool.auth.db_path, account_db=accounts.db_path, enabled=True)
    stack['app_service'].resource_service.task_settings.save(
        InvestigationTaskParameters(collect_media=False, crawler_account_id=ids[0]), 0)
    for name, value in dict(crawler_safety_enabled=True, crawler_proxy_enabled=False,
            crawler_direct_degrade_enabled=False, crawler_proxy_trial_id='', crawler_proxy_default_id='',
            crawler_proxy_pool_ids=()).items():
        monkeypatch.setattr(pipeline_module.settings, name, value)
    monkeypatch.setattr(pipeline_module.settings, 'triage_mode', 'off')
    monkeypatch.setattr(pipeline_module.settings, 'outputs_dir', tmp_path / 'outputs')
    monkeypatch.setattr(pipeline_module, 'crawler_account_store', accounts)
    monkeypatch.setattr(pipeline_module, 'auth_state_cipher', pool.pool.cipher)
    import backend.audit_agent.auth_state_cipher as cipher_module
    monkeypatch.setattr(cipher_module, 'auth_state_cipher', pool.pool.cipher)
    state = SimpleNamespace(stack=stack, store=store, ids=ids, calls=[], pipelines=[], failures=[], replace_claim=False)

    class Crawler:
        account_store = accounts
        media_crawler_dir = Path(os.environ['MEDIACRAWLER_DIR'])

        def run_search(self, **kwargs):
            pytest.fail('single-post entry must never search, including triage_mode=off')

        def run_detail(self, platform, key, **kwargs):
            assert key == A.rsplit('/', 1)[-1]
            assert kwargs['source_keyword'] == ''
            assert kwargs['stream_items'] is False and kwargs['content_callback'] is None
            operation = current_read_operation()
            account = kwargs['account_id']
            assert operation.identity.account_id == account
            state.calls.append(account)
            operation.environment(account)
            kind = state.failures.pop(0) if state.failures else 'empty'
            record = dict(version=1, identity=asdict(operation.identity), status='success' if kind == 'empty' else 'failed',
                kind=kind, scope='account' if kind == 'auth_invalid' else 'unknown',
                code={'empty': 'READ_COMPLETE', 'auth_invalid': 'ACCOUNT_AUTH_INVALID', 'empty_output': 'COLLECTION_EMPTY_OUTPUT'}[kind],
                cleanup_complete=True, producer_phase='detail', internal_startup_retries=0, effect='read')
            os.write(operation.pass_fds[0], json.dumps(record).encode())
            operation.capture_after_drain()
            operation._adapter_returned = True
            if kind != 'empty':
                raise CrawlerReadError(operation)
            if state.replace_claim:
                with store._connect() as db:
                    db.execute("UPDATE investigation_runs SET claim_token='replacement' WHERE id=?", (state.run.id,))
            item = dict(aweme_id=key, desc='offline target video', source_keyword='', aweme_type=0,
                        video_download_url='https://example.invalid/video.mp4')
            if kwargs.get('status_callback'):
                kwargs['status_callback']('评论采集中：本次已采集 1 条评论')
            return CrawlOutput(platform, [item], [dict(comment_id='c1', aweme_id=key, content='evidence')], Path(kwargs['save_root']))

    @contextmanager
    def route(account_id):
        yield SimpleNamespace(snapshot=SimpleNamespace(operation_id='route-' + account_id,
            observed_exit_ip='192.0.2.1', exit_generation=1))

    ingestion = IngestionStore(tmp_path / 'ingestion.sqlite3')
    def pipeline_factory(job_id):
        pipeline = pipeline_module.AuditPipeline.__new__(pipeline_module.AuditPipeline)
        pipeline.job_id, pipeline.crawler, pipeline.ingestion = job_id, Crawler(), ingestion
        pipeline.audit_results = AuditResultStore(ingestion.db_path)
        pipeline.qwen = SimpleNamespace(provider_failure='')
        pipeline.prompt_profile_snapshot, pipeline.rule_snapshot = {}, {}
        pipeline.audit_config_revision_id, pipeline.authoritative_m3 = '', False
        pipeline._recovery_route_operation = route
        state.pipelines.append(pipeline)
        return pipeline
    execution = adapter(stack, pipeline_factory=pipeline_factory)
    monkeypatch.setattr(pipeline_module, 'job_store', execution.job_store)
    state.execution, state.ingestion = execution, ingestion

    def confirm(formal=False):
        _, draft = detail_draft(stack, content, formal)
        preview = stack['app_service'].get_confirmation_preview(draft.id, principal=P)
        assert preview.can_confirm, preview.blockers
        queued = stack['app_service'].confirm_and_queue(command(draft).model_copy(update={
            'expected_task_settings_revision': preview.task_settings_revision}), principal=P)
        job = execution.ensure_job(queued)
        run = store.claim_next('single-post-worker')
        store.admission.start(run.id, run.claim_token)
        store.bind_job(run.id, run.claim_token, job)
        state.run, state.job = store.get_run_for_worker(run.id), job
        payload = json.loads(store.admission.for_task(run.id)['payload_json'])
        assert payload['collection_recovery_protocol'] == 1 and payload['crawl_mode'] == 'detail'
        assert payload['post_url'] == A
        execution.job_store.update_control(job, analysis_paused=True)
        state.configuration = dict(execution.verify_run_job(state.run), _authoritative_m3_contract=True)
        return state

    def invoke():
        worker = InvestigationWorker.__new__(InvestigationWorker)
        worker.store, worker.execution_adapter = store, execution
        with _LeaseHeartbeat(store, state.run.id, state.run.claim_token, interval_seconds=.05) as lease:
            with execution_context(store.admission, state.run.id, state.run.claim_token):
                worker._run_pipeline_with_recovery(state.run, state.job, state.configuration, lease)
        return execution.job_store.get(state.job)
    def summary():
        with _LeaseHeartbeat(store, state.run.id, state.run.claim_token, interval_seconds=.05):
            with execution_context(store.admission, state.run.id, state.run.claim_token):
                return execution.collection_recovery_summary(state.run)
    state.confirm, state.invoke, state.summary = confirm, invoke, summary
    state.snapshot = lambda: CollectionRecoveryStore(store.db_path, state.run.id, state.run.claim_token, local_health_check=lambda: None).snapshot()
    return state


@pytest.mark.parametrize('formal', [False, True])
def test_confirmed_detail_worker_runs_real_factory_with_triage_off(single_post, formal):
    s = single_post.confirm(formal)
    job = s.invoke()
    assert len(s.calls) == 1, job.get('error')
    assert job['crawl_status'] == 'completed', job.get('error')
    messages = [entry['message'] for entry in job['logs']]
    assert '单帖调查：准备采集指定作品，正在申请账号和采集资源' in messages
    assert '等待 MediaCrawler 爬取锁：dy' not in messages
    assert '评论采集中：本次已采集 1 条评论' in messages
    assert any('证据校验完成' in text for text in messages)
    assert len(s.ingestion.validated_refs_for_task(s.job)) == 1
    state = s.snapshot()
    assert state['plan']['work_units'] == 1 and state['launches'] == 1
    assert all(attempt['phase'] == 'detail' for attempt in state['attempts'].values())
    assert s.pipelines[-1]._collection_recovery_runner is not None
    from backend.audit_agent.collection_recovery_reporting import summarize_recovery
    assert s.summary() == summarize_recovery(state)
    assert s.snapshot() == state


@pytest.mark.parametrize('failures, expected', [(['auth_invalid', 'auth_invalid'], 3), (['empty_output'], 2)])
def test_detail_retry_uses_real_pool_and_durable_receipt(single_post, failures, expected):
    s = single_post.confirm()
    s.failures = list(failures)
    job = s.invoke()
    assert job['crawl_status'] == 'completed', job.get('error')
    assert len(s.calls) == expected
    if failures[0] == 'auth_invalid':
        assert len(set(s.calls)) == 3
    else:
        assert s.calls[0] == s.calls[1]
    before = s.snapshot()
    s.invoke()
    assert len(s.calls) == expected
    assert s.snapshot() == before
    from backend.audit_agent.collection_recovery_reporting import summarize_recovery
    assert s.summary() == summarize_recovery(before)
    assert s.snapshot() == before
    assert len(s.ingestion.validated_refs_for_task(s.job)) == 1


def test_replacement_claim_reopens_completed_receipt_without_budget_refill(single_post):
    from backend.investigation_creation.store import InvestigationCreationStore
    s = single_post.confirm()
    s.invoke()
    before = s.snapshot()
    old_pipeline = s.pipelines[-1]
    # Simulate the persisted claim handoff; the fresh Worker must consume the
    # old completed READ, not allocate a new task or reset its frozen budget.
    with s.store._connect() as db:
        db.execute("UPDATE investigation_runs SET claim_token='replacement' WHERE id=?", (s.run.id,))
        db.execute("UPDATE task_admissions SET execution_token='replacement' WHERE task_id=?", (s.run.id,))
    s.execution.creation_store = InvestigationCreationStore(s.store.db_path, account_db=s.store.admission.account_db)
    s.run = s.execution.creation_store.get_run_for_worker(s.run.id)
    job = s.invoke()
    assert job['crawl_status'] == 'completed', job.get('error')
    assert s.pipelines[-1] is not old_pipeline and len(s.calls) == 1
    assert s.snapshot() == before
    from backend.audit_agent.collection_recovery_reporting import summarize_recovery
    assert s.summary() == summarize_recovery(before)
    assert s.snapshot() == before
    assert len(s.ingestion.validated_refs_for_task(s.job)) == 1


def test_lost_claim_after_read_never_delivers_to_ingestion(single_post):
    from backend.investigation_creation.errors import LeaseLostError
    s = single_post.confirm()
    s.replace_claim = True
    with pytest.raises(LeaseLostError):
        s.invoke()
    assert len(s.calls) == 1
    assert not s.ingestion.validated_refs_for_task(s.job)


def test_busy_accounts_wait_in_existing_recovery_pool(single_post, monkeypatch):
    from backend.audit_agent.collection_recovery_runner import CollectionRecoveryRunner
    from test_on_demand_accounts import busy
    s = single_post.confirm()
    pauses = []
    original = CollectionRecoveryRunner.wait_pause
    with busy(*s.ids) as release:
        def pause(runner, seconds):
            assert not s.calls
            pauses.append(seconds)
            release()
            original(runner, min(seconds, .01))
        monkeypatch.setattr(CollectionRecoveryRunner, 'wait_pause', pause)
        job = s.invoke()
    assert pauses and job['crawl_status'] == 'completed', job.get('error')
    assert len(s.calls) == 1
    state = s.snapshot()
    assert state['active_wait'] is None and state['busy_scans'] >= 1
    wait = s.pipelines[-1]._collection_recovery_runner.local_wait
    assert wait is not None and not wait.active and wait.used_ms > 0
    assert state['launches'] == 1 and state['auth_failures'] == 0


@pytest.mark.parametrize('tamper', ['contract_target', 'detail_descriptor', 'budget', 'attempt_phase'])
def test_summary_rejects_persisted_target_work_and_budget_tampering(single_post, tamper):
    from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
    s = single_post.confirm()
    s.invoke()
    state = s.snapshot()
    contract = state['works']['ordinary-contract']['descriptor']['contract']
    work = state['works']['single-post:detail:' + A.rsplit('/', 1)[-1]]
    if tamper == 'contract_target':
        contract['post_url'] = 'https://www.douyin.com/video/7713537910259250826'
    elif tamper == 'detail_descriptor':
        work['descriptor']['input']['content_key'] = '7713537910259250826'
    elif tamper == 'budget':
        # Even mutually consistent ledger/contract budgets must retain the
        # single target's frozen bound of exactly one work unit.
        state['plan']['work_units'] = contract['budget_plan']['work_units'] = 2
    else:
        next(iter(state['attempts'].values()))['phase'] = 'search'
    with s.store._connect() as db:
        db.execute('UPDATE collection_recovery_runs SET state=? WHERE run_id=?',
                   (json.dumps(state), s.run.id))
        receipts = list(db.execute('SELECT * FROM collection_recovery_receipts WHERE run_id=? ORDER BY token', (s.run.id,)))
    with pytest.raises(RecoveryDeferred) as error:
        s.summary()
    assert error.value.reason == 'recovery_summary_reconciliation_required'
    assert s.snapshot() == state and len(s.calls) == 1
    with s.store._connect() as db:
        assert list(db.execute('SELECT * FROM collection_recovery_receipts WHERE run_id=? ORDER BY token', (s.run.id,))) == receipts


@pytest.mark.parametrize('formal', [False, True])
def test_analysis_resume_uses_verified_detail_without_new_reads_or_audit(single_post, formal):
    from backend.audit_agent.collection_recovery_reporting import summarize_recovery
    s = single_post.confirm(formal)
    s.invoke()
    before = s.snapshot()
    previous = s.pipelines[-1]
    refs = s.ingestion.validated_refs_for_task(s.job)
    assert len(refs) == 1 and refs[0]['analyze_status'] != 'completed'
    s.configuration = dict(s.configuration, _resume_action='resume_analysis')
    job = s.invoke()
    resumed = s.pipelines[-1]
    assert resumed is not previous and resumed._ordinary_recovery_enabled
    assert resumed.authoritative_m3
    verified = resumed._m3_snapshot_validator()
    assert verified['crawl_mode'] == 'detail' and verified['post_url'] == A
    assert verified['max_total_notes'] == verified['analyze_limit'] == 1
    assert job['control']['analysis_paused'] is True
    assert job['status'] == 'analysis_paused' and job['analysis_status'] == 'paused', job.get('error')
    assert not job['items'] and not job.get('error')
    assert s.ingestion.validated_refs_for_task(s.job) == refs
    assert len(s.calls) == 1 and s.snapshot() == before
    assert s.summary() == summarize_recovery(before)
    assert s.snapshot() == before


def test_user_stop_blocks_reentry_then_resume_reuses_original_receipt(single_post):
    from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
    s = single_post.confirm()
    s.invoke()
    before = s.snapshot()
    s.execution.job_store.update_control(s.job, crawl_stop_requested=True)
    s.configuration = dict(s.configuration, _resume_action='resume_crawl')
    with pytest.raises(RecoveryDeferred) as error:
        s.invoke()
    assert error.value.reason == 'user_stopped'
    assert len(s.calls) == 1 and s.snapshot() == before
    # The stop bit remains authoritative until an explicit resume clears it.
    assert s.execution.job_store.control(s.job)['crawl_stop_requested'] is True
    s.execution.job_store.update_control(s.job, crawl_stop_requested=False)
    job = s.invoke()
    assert job['crawl_status'] == 'completed', job.get('error')
    assert len(s.calls) == 1 and s.snapshot() == before
    assert len(s.ingestion.validated_refs_for_task(s.job)) == 1


@pytest.mark.parametrize('field, value', [
    ('max_comments', 99),
    ('collect_media', True),
    ('post_url', 'https://www.douyin.com/video/7713537910259250826'),
])
def test_summary_rejects_admission_drift_without_ledger_mutation(single_post, field, value):
    from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
    s = single_post.confirm()
    s.invoke()
    before = s.snapshot()
    with s.store._connect() as db:
        payload = json.loads(db.execute('SELECT payload_json FROM task_admissions WHERE task_id=?', (s.run.id,)).fetchone()[0])
        assert payload[field] != value
        payload[field] = value
        db.execute('UPDATE task_admissions SET payload_json=? WHERE task_id=?', (json.dumps(payload), s.run.id))
        receipts = list(db.execute('SELECT * FROM collection_recovery_receipts WHERE run_id=? ORDER BY token', (s.run.id,)))
    with pytest.raises(RecoveryDeferred) as error:
        s.summary()
    assert error.value.reason == 'recovery_summary_reconciliation_required'
    assert s.snapshot() == before and len(s.calls) == 1
    with s.store._connect() as db:
        assert list(db.execute('SELECT * FROM collection_recovery_receipts WHERE run_id=? ORDER BY token', (s.run.id,))) == receipts


@pytest.mark.parametrize('marker', ['missing', None, True, 3])
@pytest.mark.parametrize('clear_mode', [False, True])
def test_summary_requires_valid_protocol_even_when_admission_mode_missing(single_post, marker, clear_mode):
    from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
    s = single_post.confirm()
    s.invoke()
    before = s.snapshot()
    with s.store._connect() as db:
        payload = json.loads(db.execute('SELECT payload_json FROM task_admissions WHERE task_id=?', (s.run.id,)).fetchone()[0])
        if marker == 'missing':
            payload.pop('collection_recovery_protocol')
        else:
            payload['collection_recovery_protocol'] = marker
        if clear_mode:
            payload['crawl_mode'] = None
        db.execute('UPDATE task_admissions SET payload_json=? WHERE task_id=?', (json.dumps(payload), s.run.id))
        receipts = list(db.execute('SELECT * FROM collection_recovery_receipts WHERE run_id=? ORDER BY token', (s.run.id,)))
    with pytest.raises(RecoveryDeferred) as error:
        s.summary()
    assert error.value.reason == 'recovery_summary_reconciliation_required'
    assert s.snapshot() == before and len(s.calls) == 1
    with s.store._connect() as db:
        assert list(db.execute('SELECT * FROM collection_recovery_receipts WHERE run_id=? ORDER BY token', (s.run.id,))) == receipts


@pytest.mark.parametrize('tamper', ['missing_marker', 'invalid_max_notes'])
def test_analysis_resume_cannot_downgrade_invalid_detail_admission(single_post, tamper):
    from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
    s = single_post.confirm()
    s.invoke()
    before = s.snapshot()
    refs = s.ingestion.validated_refs_for_task(s.job)
    previous = s.pipelines[-1]
    with s.store._connect() as db:
        payload = json.loads(db.execute('SELECT payload_json FROM task_admissions WHERE task_id=?', (s.run.id,)).fetchone()[0])
        if tamper == 'missing_marker':
            payload.pop('collection_recovery_protocol')
        else:
            payload['max_notes'] = 2
        db.execute('UPDATE task_admissions SET payload_json=? WHERE task_id=?', (json.dumps(payload), s.run.id))
    s.configuration = dict(s.configuration, _resume_action='resume_analysis')
    with pytest.raises(RecoveryDeferred) as error:
        s.invoke()
    assert error.value.reason == 'single_post_recovery_not_enabled'
    resumed = s.pipelines[-1]
    assert resumed is not previous and not resumed._ordinary_recovery_enabled
    job = s.execution.job_store.get(s.job)
    assert not job['items'] and job['analysis_status'] != 'completed'
    assert s.ingestion.validated_refs_for_task(s.job) == refs
    assert len(s.calls) == 1 and s.snapshot() == before


def test_worker_completion_cannot_skip_detail_summary_when_marker_removed(single_post):
    from backend.investigation_creation.contracts import RunStatus
    s = single_post.confirm()
    s.invoke()
    before = s.snapshot()
    with s.store._connect() as db:
        payload = json.loads(db.execute('SELECT payload_json FROM task_admissions WHERE task_id=?', (s.run.id,)).fetchone()[0])
        payload.pop('collection_recovery_protocol')
        db.execute('UPDATE task_admissions SET payload_json=? WHERE task_id=?', (json.dumps(payload), s.run.id))
    s.execution.job_store.update(s.job, status='completed', analysis_status='completed')
    worker = InvestigationWorker(s.store, execution_adapter=s.execution,
        report_adapter=SimpleNamespace(), session_adapter=SimpleNamespace(), heartbeat_interval_seconds=.05)
    completed = dict(status='completed', control={}, task_stats=dict(
        ingested_count=1, completed_analysis_count=1, queued_analysis_count=0, failed_analysis_count=0))
    with execution_context(s.store.admission, s.run.id, s.run.claim_token):
        result = worker._classify_job_result(s.run, s.job, job_state=completed)
    assert result.status == RunStatus.INTERRUPTED
    assert result.error_code == 'collection_recovery_recovery_summary_reconciliation_required'
    assert s.store.get_report_binding(s.run.id) is None
    assert len(s.calls) == 1 and s.snapshot() == before
