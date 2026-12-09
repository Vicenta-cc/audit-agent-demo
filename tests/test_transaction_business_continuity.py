"""Three private users reach publication through real transactions and child READs.

External rows, downloaded bytes and model responses are fixed. Real child READ
protocol, comment parsing/decoding/audit, transactions and publication stay active.
"""
from contextlib import closing, contextmanager
import faulthandler
import inspect
import json
import multiprocessing
import os
import signal
import subprocess
import sqlite3
import threading
import time
import traceback

import pytest

from test_investigation_creation_conversation import creation_stack
from test_ruleset_proposal_presentation import content
from test_startup_continuity_protocol import install_real_child


def confirm_private_users(creation_stack, content, monkeypatch, tmp_path, user_count, case):
    from backend.audit_agent.config import settings
    from backend.application_auth.store import AuthStore
    from backend.application_auth.service import ApplicationAuthService
    from backend.task_admission.store import AdmissionStore
    from backend.investigation_creation.principal import Principal
    from backend.audit_agent.task_settings import TaskSettingsStore
    from test_geographic_runtime_freeze import _adapter, _command
    from crawler_auth_fixtures import mark_camoufox_login_verified
    import test_unified_draft_configuration as helpers
    import test_investigation_creation_conversation as turns

    stack = creation_stack
    store = stack['creation_store']
    accounts = stack['app_service'].resource_service.crawler_account_store
    for key, value in dict(app_auth_mode='required', app_auth_db=store.db_path,
            triage_mode='select', task_execution_capacity=3, task_analysis_capacity=3,
            task_resource_lock_dir=tmp_path/'locks', crawler_browser_profile_root=tmp_path/'profiles',
            request_scheduler_db=tmp_path/'requests.db').items():
        monkeypatch.setattr(settings, key, value)
    auth = AuthStore(store.db_path, activation_mode='created_at')
    service = ApplicationAuthService(auth)
    resources = stack['app_service'].resource_service
    resources.crawler_account_authorizer = service.can_use_crawler_account
    resources.configuration_resolver.crawler_account_authorizer = service.can_use_crawler_account
    store.admission = AdmissionStore(store.db_path, auth_db=store.db_path,
                                    account_db=stack['resource_db'], enabled=True)
    task = TaskSettingsStore(stack['resource_db'])
    task.save(dict(max_total_notes=1, analyze_limit=1, max_comments=0), task.get()['revision'])
    with accounts._connect() as db:
        db.execute("UPDATE crawler_accounts SET access_scope='private'")
    runs, ids = [], []
    original_run = helpers.run
    for lane in range(user_count):
        user = auth.create_user(username=f'continuity-{lane}', password='Offline-Only-593!',
                                activation_mode='created_at')
        principal = Principal(user['id'])
        account = accounts.create(platform='dy', display_name=f'continuity-{lane}')
        ids.append(account['id'])
        accounts.save_auth_state(account['id'], 'synthetic-fixture-ciphertext')
        mark_camoufox_login_verified(accounts, account['id'])
        with accounts._connect() as db:
            db.execute("UPDATE crawler_accounts SET access_scope='private' WHERE id=?", (account['id'],))
        auth.register_crawler_account(account['id'], principal.id)
        if lane == 0 and case == 'rotation':
            spare = accounts.create(platform='dy', display_name='continuity-spare')
            accounts.save_auth_state(spare['id'], 'synthetic-fixture-ciphertext')
            mark_camoufox_login_verified(accounts, spare['id'])
            with accounts._connect() as db:
                db.execute("UPDATE crawler_accounts SET access_scope='private' WHERE id=?", (spare['id'],))
            auth.register_crawler_account(spare['id'], principal.id)
            stack['continuity_spare'] = spare['id']
        monkeypatch.setattr(helpers, 'P', principal)
        monkeypatch.setattr(turns, 'Principal', lambda *a, p=principal, **kw: p)
        stack['principals'].current = principal
        monkeypatch.setattr(helpers, 'run', lambda s, body, lane=lane:
                            original_run(s, body, client_message_id=f'continuity-{lane}'))
        first, _, _, _, _, args = helpers.prepare(stack, content)
        args['platform'] = 'dy'
        result, _, _ = helpers.call(stack, first['session_id'], args)
        assert result['status'] == 'ok', result
        draft = result['data']['draft']
        preview = stack['app_service'].get_confirmation_preview(draft['id'], principal=principal)
        command = _command(dict(draft_id=draft['id'], revision=draft['current_revision'])).model_copy(
            update=dict(idempotency_key=f'continuity-{lane}', expected_task_settings_revision=preview.task_settings_revision))
        runs.append(stack['app_service'].confirm_and_queue(command, principal=principal))
    adapter = _adapter(stack)
    adapter.creation_store = store
    for run in runs:
        adapter.ensure_job(run)
    stack['continuity_runs'], stack['continuity_accounts'] = runs, ids
    return adapter, adapter.verify_run_job(runs[0])


@pytest.fixture
def ordinary_confirmed(request, creation_stack, content, monkeypatch, tmp_path, user_count, case):
    """Extend the existing real user/private-account confirmation before freezing."""
    import test_unified_draft_configuration as helpers
    from backend.audit_agent.task_settings import TaskSettingsStore
    original = helpers.prepare
    def two_terms(stack, supplied):
        settings = TaskSettingsStore(stack['resource_db'])
        settings.save(dict(max_total_notes=2, analyze_limit=2, max_comments=3), settings.get()['revision'])
        first, context, manager, rule, word, args = original(stack, supplied)
        word = manager.update(word['edit_id'], 1, [{'operation': 'upsert_entry',
            'values': dict(term='离线第二词', kind='variant', parent_id='main-1')}], **context)
        assert len(word['search_terms']) == 2
        args['lexicon_ref'] = word['resource_ref']
        return first, context, manager, rule, word, args
    monkeypatch.setattr(helpers, 'prepare', two_terms)
    return confirm_private_users(creation_stack, content, monkeypatch, tmp_path, user_count, case)


from pathlib import Path
from datetime import datetime, timedelta
from contextlib import asynccontextmanager
import hashlib
import sys
import wave


POLICY = dict(crawler_new_account_days=3, crawler_slow_factor=3,
    crawler_shared_exit_active_limit=2, request_concurrency=1, request_min_interval=2.,
    task_execution_capacity=3, task_analysis_capacity=3)


def make_assets(root):
    from PIL import Image, ImageDraw
    from test_startup_continuity_protocol import REAL_POPEN
    root.mkdir()
    picture = Image.new('RGB', (320, 240), 'white')
    ImageDraw.Draw(picture).text((20, 60), 'OFFLINE AUDIT 2026', fill='black')
    picture.save(root / 'image.png')
    frames = [Image.new('RGB', (64, 48), (i * 20, 10, 50)) for i in range(12)]
    frames[0].save(root / 'animation.gif', save_all=True, append_images=frames[1:], duration=100, loop=0)
    ffmpeg = str(Path(os.environ['FFMPEG_PATH']).resolve())
    command = [ffmpeg, '-nostdin', '-y', '-f', 'lavfi', '-i', 'color=c=blue:s=320x240:r=10',
        '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=16000', '-t', '3',
        '-map', '0:v', '-map', '1:a', '-c:v', 'libx264', '-pix_fmt', 'yuv420p',
        '-c:a', 'aac', '-shortest', str(root / 'video.mp4')]
    process = REAL_POPEN(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    stdout, stderr = process.communicate(timeout=30)
    assert process.returncode == 0, stderr.decode()
    import cv2
    capture = cv2.VideoCapture(str(root / 'video.mp4'))
    ok, frame = capture.read()
    capture.release()
    assert ok and frame.shape[:2] == (240, 320)
    (root / 'generation.json').write_text(json.dumps(dict(command=command, exit_code=process.returncode)))
    return root


def install_providers(monkeypatch, model, assets, observations):
    """Only external model/ASR and HTTP response bytes are fixed."""
    import requests
    import httpx
    from backend.audit_agent.qwen_client import QwenClient
    from backend.audit_agent.xfyun_asr import XfyunASRClient
    from backend.audit_agent import pipeline as module
    for key, value in dict(ocr_enabled=True, ocr_engine='vlm_ocr_translate', use_remote_ocr=False,
            asr_engine='xfyun', use_remote_asr=False, use_remote_vlm=False,
            dashscope_api_key='offline-test-key', xfyun_app_id='offline',
            xfyun_api_key='offline', xfyun_api_secret='offline').items():
        monkeypatch.setattr(module.settings, key, value)
    def record(kind, supplied, **extra):
        context = {}
        for frame in inspect.stack(context=0):
            local = frame.frame.f_locals
            instance = local.get('self')
            if getattr(instance, 'job_id', None):
                context.setdefault('job', instance.job_id)
                if getattr(instance, '_audit_note_id', None):
                    context.setdefault('content', instance._audit_note_id)
            subject = local.get('subject')
            if getattr(subject, 'note_id', None):
                context.setdefault('content', subject.note_id)
            if kind == 'triage' and local.get('content_key'):
                context['content'] = str(local['content_key'])
            if local.get('state_id'):
                context.setdefault('state_id', str(local['state_id']))
            if local.get('image_path'):
                context.setdefault('image_path', str(local['image_path']))
        observations.append(dict(kind=kind, context=context, input_hash=hashlib.sha256(json.dumps(supplied,
            sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest(),
            pid=os.getpid(), at=time.monotonic(), **extra))
    def visual_response(url, **kwargs):
        parts = kwargs['json']['messages'][-1]['content']
        if isinstance(parts, str):
            prompt = parts
            if '你是内容风险初筛器' in prompt:
                kind = 'triage'
                response = dict(content_type='其他', suspicion='strong', risk_score=80,
                    matched_terms=[], locations=[], reason='离线固定初筛响应')
            elif 'audit_fusion_v4' in prompt:
                kind = 'fusion'
                response = dict(schema_version='audit_fusion_v4', content_title='离线完整媒体记录',
                    summary='离线固定响应，无已确认违规依据。', decision_suggestion='pass',
                    risk_level_suggestion='none', primary_risk='', categories=[], evidence_items=[], rule_matches=[])
            elif '输入 JSON：\n' in prompt:
                supplied = json.loads(prompt.split('输入 JSON：\n', 1)[1])
                assert 'comments' in supplied, prompt[:200]
                kind = 'comment_text'
                response = {'comments': [dict(id=c['comment_id'], s=0, risk_level='none', lib='', t='',
                    rb='无风险', q=c['source_text']) for c in supplied['comments']]}
            else:
                raise AssertionError('Unexpected text provider prompt: ' + prompt[:200])
            record(kind, kwargs['json'])
            result = requests.Response()
            result.status_code = 200
            result._content = json.dumps({'choices': [{'message': {'content': json.dumps(response)},
                'finish_reason': 'stop'}]}).encode()
            return result
        prompt = '\n'.join(p['text'] for p in parts if p['type'] == 'text')
        images = [p['image_url']['url'] for p in parts if p['type'] == 'image_url']
        assert images and all(i.startswith('data:') for i in images)
        if 'OCR 与翻译器' in prompt:
            kind, response = 'ocr', dict(text='OFFLINE AUDIT 2026', text_zh='离线审核2026', language='zh', confidence='high')
        elif 'resource_id' in prompt and 'judgeable' in prompt:
            supplied = json.loads(prompt.rsplit('\n', 1)[1])
            kind = 'comment_gif' if supplied.get('frame_ids') else 'comment_png'
            response = dict(resource_id=supplied['resource_id'], judgeable=True, reason='clear', findings=[])
        elif 'segment_summary' in prompt:
            kind, response = 'video_sheet', dict(segment_summary='离线视频蓝色画面', segment_score=0,
                visual_risks=[], ocr_risks=[], asr_risks=[])
        elif 'visual_summary' in prompt:
            kind, response = 'body_image', dict(visual_summary='离线图片文字', risk_items=[])
        else:
            raise AssertionError('Unexpected visual provider prompt: ' + prompt[:200])
        record(kind, kwargs['json'])
        result = requests.Response()
        result.status_code = 200
        result._content = json.dumps({'choices': [{'message': {'content': json.dumps(response)}, 'finish_reason': 'stop'}]}).encode()
        return result
    monkeypatch.setattr('backend.audit_agent.qwen_client.requests.post', visual_response)
    monkeypatch.setattr(module.QwenClient, 'validate_authoritative_vision_configuration',
        QwenClient.validate_authoritative_vision_configuration, raising=False)
    client = QwenClient()
    monkeypatch.setattr(model, 'analyze_image', client.analyze_image, raising=False)
    monkeypatch.setattr(model, 'audit_text', client.audit_text)
    monkeypatch.setattr(model, 'last_raw_response', client.last_raw_response, raising=False)
    async def asr(provider, pcm):
        duration = len(pcm) / 32000
        assert duration >= 2 and any(pcm)
        record('asr', hashlib.sha256(pcm).hexdigest(), duration=duration, size=len(pcm))
        return [dict(sn=1, ws=[dict(bg=0, cw=[dict(w='离线音频测试', lg='zh', sc=99)])])], 'offline-sid'
    monkeypatch.setattr(XfyunASRClient, '_stream_pcm', asr)
    @asynccontextmanager
    async def stream(client, method, url, **kwargs):
        assert method == 'GET' and str(url).startswith('https://example.test/')
        name = str(url).rsplit('/', 1)[-1]
        assert name in {'image.png', 'animation.gif'}
        record('media_http', str(url), event='start')
        response = httpx.Response(200, content=(assets / name).read_bytes(),
                                  request=httpx.Request(method, url))
        try:
            yield response
        finally:
            record('media_http', str(url), event='end')
            await response.aclose()
    monkeypatch.setattr(httpx.AsyncClient, 'stream', stream)


def process_policy(tmp_path, accounts, processes):
    from backend.audit_agent.config import settings
    helper = Path(__file__).resolve().parents[1] / 'scripts/crawler_proxy_probe.py'
    ffmpeg = Path(os.environ['FFMPEG_PATH']).resolve()
    def validate(command, kwargs):
        if command[:2] == [str(settings.crawler_login_python), str(helper)]:
            assert len(command) == 5 and command[2] == '--account-id' and command[4] == '--hold-context'
            assert command[3] in accounts
            env = kwargs['env']
            for key in ('HOME', 'XDG_CACHE_HOME', 'TMPDIR', 'CRAWLER_BROWSER_PROFILE_ROOT'):
                assert Path(env[key]).resolve().is_relative_to(tmp_path.resolve()), (key, env[key])
            assert kwargs.get('pass_fds') and kwargs.get('start_new_session') is True
            processes.append(dict(kind='real_browser_helper', command=command, at=time.monotonic()))
            return True
        if Path(command[0]).is_absolute() and Path(command[0]).resolve() == ffmpeg:
            # Only bounded private media inputs/outputs; no URLs or arbitrary protocols.
            assert not any('://' in str(x) for x in command)
            for i, value in enumerate(command):
                if value == '-i':
                    assert Path(command[i+1]).resolve().is_relative_to(tmp_path.resolve())
            assert command[-1] in {'-', '/dev/null'} or Path(command[-1]).resolve().is_relative_to(tmp_path.resolve()), command
            processes.append(dict(kind='ffmpeg', command=command, at=time.monotonic()))
            return True
        return False
    return validate


@pytest.mark.parametrize(('case', 'user_count'), [('smoke', 1), ('round1', 3), ('round2', 3), ('round3', 3), ('rotation', 3), ('unknown', 3), ('slow', 3)])
def test_three_private_users_full_media(request, creation_stack, content, tmp_path,
        monkeypatch, ordinary_confirmed, case, user_count):
    from backend.audit_agent.config import settings
    from backend.audit_agent.collection_recovery_store import CollectionRecoveryStore
    from backend.investigation_creation.worker import InvestigationWorker
    from backend.task_admission.resources import ExecutionLeaseBundle
    assets = make_assets(tmp_path / 'fixture-assets')
    for name, value in POLICY.items():
        monkeypatch.setattr(settings, name, value)
    runs = creation_stack['continuity_runs']
    accounts = creation_stack['continuity_accounts']
    process_events, protocol_reads, rotation_first, launched = [], [], [], []
    rotation_pool = {accounts[0], creation_stack.get('continuity_spare', '')}
    def read_options(phase, kw, key):
        from backend.audit_agent.crawler_read_operation import current_read_operation
        op = current_read_operation()
        protocol_reads.append(dict(phase=phase, keyword=kw.get('keyword', kw.get('source_keyword', '')),
            content=key, account=kw['account_id'], attempt=op.identity.attempt_id, at=time.monotonic()))
        with (output / f'live-reads-{os.getpid()}.jsonl').open('a') as stream:
            stream.write(json.dumps(protocol_reads[-1], ensure_ascii=False) + '\n')
        if case == 'rotation' and kw['account_id'] in rotation_pool and not rotation_first:
            rotation_first.append(kw['account_id'])
        result = ['--fixture-assets', str(assets)]
        if case == 'unknown' and kw['account_id'] == accounts[0] and phase == 'search' and kw.get('keyword') == '离线第二词':
            result += ['--omit-result']
        if case == 'rotation' and rotation_first and kw['account_id'] == rotation_first[0] and phase == 'search' and kw.get('keyword') == '离线第二词':
            result += ['--auth-rejected']
        return result
    from backend.audit_agent.triage import TriageEngine
    actual_score = TriageEngine.score
    workflow, reads, children = install_real_child(request, creation_stack, tmp_path, monkeypatch,
        process_validator=process_policy(tmp_path, accounts + ([creation_stack['continuity_spare']] if case == 'rotation' else []), process_events), read_options=read_options,
        detail_subdirectory='detail-assets',
        process_observer=lambda command, child: launched.append((command, child)))
    monkeypatch.setattr(TriageEngine, 'score', actual_score)
    worker, adapter, crawler, model, events, pipelines, reports, report_store = workflow
    # Bind constructors to the same real, already migrated private stores before fork.
    from backend.audit_agent import pipeline as pipeline_module
    monkeypatch.setattr(pipeline_module, 'IngestionStore', lambda: adapter.ingestion_store)
    monkeypatch.setattr(pipeline_module, 'AuditResultStore', lambda: adapter.audit_result_store)
    monkeypatch.setattr(settings, 'app_auth_mode', 'required')
    monkeypatch.setattr('backend.audit_agent.crawler_account_store.crawler_account_store', adapter.crawler_account_store)
    from backend.audit_agent import crawler_route
    monkeypatch.setattr(crawler_route, '_store', crawler_route.get_proxy_store(adapter.crawler_account_store))
    if case != 'slow':
        with adapter.crawler_account_store._connect() as db:
            db.execute('UPDATE crawler_accounts SET auth_state_updated_at=?', ((datetime.now()-timedelta(days=4)).isoformat(),))
    observations = []
    install_providers(monkeypatch, model, assets, observations)
    # Browser resources are explicit read-only dependency paths, never an old profile.
    for name, value in {
        'crawler_camoufox_executable': '/Users/ext.wanghongtao6/Documents/Codex/runtime/audit-main-local/browser/Camoufox.app/Contents/MacOS/camoufox',
        'crawler_camoufox_executable_sha256': 'a142af59a7ee143c3127672aba20abbbcf24156b0c92b506f243aac8a3eb0fdc',
        'crawler_camoufox_browser_version': '156.0.1-beta.39',
        'crawler_login_python': '/Users/ext.wanghongtao6/Documents/Codex/runtime/audit-main-local/venv-crawler/bin/python',
    }.items():
        monkeypatch.setattr(settings, name, value)
    output = tmp_path / 'final-evidence'
    output.mkdir()
    (output / 'config.json').write_text(json.dumps({**POLICY, 'heartbeat_seconds':(.2 if case == 'smoke' else 30), 'case':case, 'development_only':case == 'smoke',
        'crawler_account_min_interval':settings.crawler_account_min_interval,
        'crawler_account_requests_per_minute':settings.crawler_account_requests_per_minute,
        'media_request_interval':settings.media_request_interval,
        'ocr_enabled':settings.ocr_enabled, 'ocr_engine':settings.ocr_engine,
        'asr_engine':settings.asr_engine, 'app_auth_mode':settings.app_auth_mode,
        'db_paths':dict(creation=str(worker.store.db_path), ingestion=str(adapter.ingestion_store.db_path),
            audit=str(adapter.audit_result_store.db_path), report=str(report_store.db_path)), 'browser_sha256':settings.crawler_camoufox_executable_sha256}, indent=2))
    ctx = multiprocessing.get_context('fork')
    def lane(index):
        try:
            started = time.monotonic()
            beats = []
            periodic = threading.Event()
            original_heartbeat = worker.store.heartbeat_attempt
            def heartbeat(run, claim, stamp, **kwargs):
                result = original_heartbeat(run, claim, stamp, **kwargs)
                if result and threading.current_thread().name.startswith('m3-heartbeat-'):
                    beats.append(dict(run=run, claim_hash=hashlib.sha256(claim.encode()).hexdigest(),
                        stamp=stamp, at=time.monotonic(), thread=threading.current_thread().name))
                    with (output / f'live-heartbeats-{os.getpid()}.jsonl').open('a') as stream:
                        stream.write(json.dumps(beats[-1]) + '\n')
                    periodic.set()
                return result
            monkeypatch.setattr(worker.store, 'heartbeat_attempt', heartbeat)
            prepare = CollectionRecoveryStore.prepare
            waited = set()
            def prepared(store, *args, **kwargs):
                result = prepare(store, *args, **kwargs)
                if store.run_id not in waited:
                    waited.add(store.run_id)
                    assert periodic.wait(45), 'No actual periodic heartbeat for ' + store.run_id
                    assert any(beat['run'] == store.run_id for beat in beats)
                return result
            monkeypatch.setattr(CollectionRecoveryStore, 'prepare', prepared)
            if case == 'unknown':
                from backend.audit_agent.collection_recovery_runner import CollectionRecoveryRunner
                wait_resume = CollectionRecoveryRunner._wait_for_resume_local
                def waiting(runner, reason):
                    with (output / f'live-wait-{os.getpid()}.jsonl').open('a') as stream:
                        stream.write(json.dumps(dict(run=runner.recovery.run_id, reason=reason,
                            at=time.monotonic())) + '\n')
                    return wait_resume(runner, reason)
                monkeypatch.setattr(CollectionRecoveryRunner, '_wait_for_resume_local', waiting)
            requests_timeline = []
            from tools import persistent_request_gate as gate
            reserve = gate._try_reserve_scopes
            release = gate.release_scope_tokens
            def reserved(db_path, *args, **kwargs):
                result = reserve(db_path, *args, **kwargs)
                if result.get('delay') == 0:
                    with closing(sqlite3.connect(db_path)) as db:
                        scopes = {}
                        for scope in result['scope_tokens']:
                            state = db.execute('SELECT request_times_json FROM request_scheduler_state WHERE platform=?', (scope,)).fetchone()
                            policy = db.execute('SELECT limits_json FROM request_scheduler_policy WHERE platform=?', (scope,)).fetchone()
                            active = db.execute('SELECT count(*) FROM request_scheduler_leases WHERE platform=?', (scope,)).fetchone()[0]
                            scopes[scope] = dict(starts=json.loads(state[0]), policy=json.loads(policy[0]), active=active)
                    requests_timeline.append(dict(event='reserve', at=time.monotonic(), result=result, scopes=scopes))
                return result
            def released(db_path, tokens):
                result = release(db_path, tokens)
                requests_timeline.append(dict(event='release', at=time.monotonic(), tokens=tokens))
                return result
            monkeypatch.setattr(gate, '_try_reserve_scopes', reserved)
            monkeypatch.setattr(gate, 'release_scope_tokens', released)
            capacity = []
            acquire = ExecutionLeaseBundle.acquire_exit_capacity
            drain = ExecutionLeaseBundle._close_handles
            def acquired(bundle, exit_ip):
                before = getattr(bundle, '_exit_capacity_key', None)
                result = acquire(bundle, exit_ip)
                if result and before is None:
                    capacity.append(dict(event='acquire', execution=bundle.execution_id,
                        account=bundle.account_id, exit=exit_ip, bundle=f'{os.getpid()}:{id(bundle)}', at=time.monotonic()))
                elif not result:
                    capacity.append(dict(event='wait', execution=bundle.execution_id, at=time.monotonic()))
                return result
            def drained(bundle, **kwargs):
                had = bool(bundle._handles) and bool(getattr(bundle, '_exit_capacity_key', None))
                result = drain(bundle, **kwargs)
                if had and not bundle._handles:
                    capacity.append(dict(event='release', execution=bundle.execution_id, bundle=f'{os.getpid()}:{id(bundle)}', at=time.monotonic()))
                return result
            monkeypatch.setattr(ExecutionLeaseBundle, 'acquire_exit_capacity', acquired)
            monkeypatch.setattr(ExecutionLeaseBundle, '_close_handles', drained)
            local = InvestigationWorker(worker.store, execution_adapter=adapter,
                report_adapter=worker.report_adapter, session_adapter=worker.session_adapter,
                worker_id=f'final-{index}', heartbeat_interval_seconds=.2 if case == 'smoke' else 30, lease_timeout_seconds=120)
            result = local.run_once()
            assert all(getattr(p.ingestion, '_store', p.ingestion) is adapter.ingestion_store and p.audit_results is adapter.audit_result_store for p in pipelines)
            payload = dict(pid=os.getpid(), worker_started=started, run=result.id, status=result.status.value,
                error=result.error_code, message=result.error_message, beats=beats,
                observations=observations, capacity=capacity, requests_timeline=requests_timeline, reads=reads, protocol_reads=protocol_reads,
                processes=process_events, launched=[dict(command=c, pid=p.pid, exitcode=p.poll()) for c,p in launched], children=[dict(pid=p.pid, exitcode=p.poll()) for p in children],
                report_calls=len(reports))
            (output / f'{index}.json').write_text(json.dumps(payload, ensure_ascii=False, indent=2))
        except BaseException:
            (output / f'{index}.error').write_text(traceback.format_exc())
            raise
    processes = [ctx.Process(target=lane, args=(i,)) for i in range(user_count)]
    try:
        for process in processes:
            process.start()
        deadline = time.monotonic()+600
        unknown_stop = False
        while any(p.is_alive() for p in processes):
            assert time.monotonic() < deadline, str(output)
            if list(output.glob('*.error')):
                pytest.fail('\n'.join(p.read_text() for p in output.glob('*.error')))
            if case == 'unknown' and not unknown_stop:
                unknown_stop = finish_observed_unknown(output, runs, worker, adapter, monkeypatch)
            time.sleep(.2)
        assert all(p.exitcode == 0 for p in processes), str(output)
        results = [json.loads((output / f'{i}.json').read_text()) for i in range(user_count)]
        assert len({r['pid'] for r in results}) == user_count
        assert {r['run'] for r in results} == {r.id for r in runs}
        assert all(r['beats'] for r in results), results
        for result in results:
            for process in result['launched']:
                command = process['command']
                assert process['exitcode'] is not None, process
                # Scene candidates are optional: production falls back to real cv2.
                # Persisted decoded frames/sheets below prove that fallback completed.
                if (Path(command[0]).resolve() == Path(os.environ['FFMPEG_PATH']).resolve()
                        and len(command) == 10 and command[1:3] == ['-hide_banner', '-i']
                        and command[4] == '-vf' and command[5].startswith("select='isnan(prev_selected_t)")
                        and command[5].endswith("',showinfo")
                        and command[6:9] == ['-vsync', 'vfr', '-y']
                        and Path(command[-1]).name == 'candidate_%05d.png'):
                    continue
                if '--auth-rejected' in command:
                    assert case == 'rotation' and process['exitcode'] == 1, process
                else:
                    assert process['exitcode'] == 0, process
        for result in results:
            assert all(b['run'] == result['run'] for b in result['beats'])
            if case != 'smoke':
                assert result['beats'][0]['at'] - result['worker_started'] >= 29.9
                # A successful background thread write, not the synchronous entry renewal.
                assert all(b['thread'].startswith('m3-heartbeat-') for b in result['beats'])

        expected = 2 if case == 'unknown' else user_count
        assert sum(r['status'] == 'PUBLISHED' for r in results) == expected, results
        for result in results:
            if result['status'] != 'PUBLISHED':
                assert case == 'unknown' and result['run'] == runs[0].id
                continue
            kinds = [x['kind'] for x in result['observations']]
            for kind in ('body_image', 'video_sheet', 'ocr', 'asr', 'comment_png', 'comment_gif', 'comment_text'):
                assert kind in kinds, (kind, result)
            assert kinds.count('triage') == 20
            assert kinds.count('fusion') == 2 and kinds.count('asr') == 1
            assert kinds.count('comment_png') == kinds.count('comment_gif') == 2
            assert result['report_calls'] == 1
            run = worker.store.get_run_for_worker(result['run'])
            provider_calls = [o for o in result['observations'] if o['kind'] != 'media_http']
            fingerprints = []
            for observation in provider_calls:
                assert observation['context']['job'] == run.job_id
                assert observation['context'].get('content')
                assert observation['pid'] == result['pid']
                fingerprints.append(hashlib.sha256(json.dumps(dict(run=run.id,
                    kind=observation['kind'], context=observation['context'],
                    input_hash=observation['input_hash']), sort_keys=True).encode()).hexdigest())
            assert len(set(fingerprints)) == len(fingerprints), 'Duplicate same-bound provider input'
            (output / (run.id + '-provider-fingerprints.json')).write_text(json.dumps(fingerprints, indent=2))
            binding = worker.store.get_report_binding(run.id)
            assert binding.report_version_id == run.report_version_id and binding.state == 'PUBLISHED'
            versions = report_store.list_published_versions_for_task(run.job_id)
            assert len(versions) == 1 and versions[0]['id'] == run.report_version_id
            snapshot = report_store.load_immutable_snapshot(run.report_version_id)
            assert len(snapshot.posts) == 2
            assert adapter.ingestion_store.stats_for_task(run.job_id)['completed_analysis_count'] == 2
            assert creation_stack['conversation'].store.get_session(run.report_session_id) is not None
            persisted = assert_persisted_media(adapter, report_store, run, settings.outputs_dir / run.job_id)
            # Equal video frames may share VideoOCRTracker's real content cache;
            # concurrent first reads can both miss it. Count transport calls honestly.
            assert persisted['ocr_unique_inputs'] <= kinds.count('ocr') <= persisted['ocr_calls']
            assert kinds.count('video_sheet') == persisted['video_sheets']
            (output / (run.id + '-persisted.json')).write_text(json.dumps(persisted, ensure_ascii=False, indent=2))
        browser_profiles = []
        for metadata_path in settings.crawler_camoufox_state_root.glob('profiles/*/profile.json'):
            profile = json.loads(metadata_path.read_text())
            identity = json.loads(metadata_path.with_name('launch-identity.json').read_text())
            digest = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
            assert digest == profile['identity_hash']
            assert identity['binding'] == {key: profile[key] for key in identity['binding']}
            matching = [account for account in adapter.crawler_account_store.list()
                if hashlib.sha256(('dy:' + account['id']).encode()).hexdigest() == profile['account_key']]
            assert len(matching) == 1 and matching[0]['profile_generation'] == profile['generation']
            assert profile['version'] == settings.crawler_camoufox_browser_version
            browser_profiles.append(dict(path=str(metadata_path), account=matching[0]['id'], **profile))
        assert len(browser_profiles) >= user_count
        (output / 'browser-identities.json').write_text(json.dumps(browser_profiles, indent=2))
        assert_recovery_and_isolation(results, runs, accounts, creation_stack, adapter, case, output)
        assert_request_and_capacity_evidence(results, case, output)
        assert worker.run_once() is None
    finally:
        for process in processes:
            process.join(.5)
            if process.is_alive():
                process.terminate()
                process.join(5)


def assert_persisted_media(adapter, report_store, run, root):
    from PIL import Image
    from backend.reporting.comment_statistics import snapshot_comment_coverage
    from backend.application_auth.store import AuthStore
    from backend.audit_agent.config import settings
    with closing(sqlite3.connect(adapter.audit_result_store.db_path)) as db:
        audits = [json.loads(row[0]) for row in db.execute(
            'SELECT result_json FROM audit_results WHERE job_id=? ORDER BY id', (run.job_id,))]
    assert len(audits) == 2
    assert len({row['note_id'] for row in audits}) == 2
    image = next(row for row in audits if row['image_analyses'])
    video = next(row for row in audits if row['video_results'])
    local = image['image_analyses'][0]
    assert image['evidence_index']['image_units'][0]['audit_status'] == 'completed'
    assert local['visual_summary'] and local['ocr_text'] and not local['ocr_error']
    with Image.open(root / local['asset_rel']) as opened:
        opened.load()
        assert opened.size == (320, 240)
    v = video['video_results'][0]
    assert v['transcript']['completion_status'] == 'completed'
    assert v['transcript']['text'] and v['transcript']['segments']
    raw = root / v['transcript']['asr_raw_rel']
    assert raw.is_file() and json.loads(raw.read_text())
    assert v['ocr_metrics']['enabled'] and v['ocr_metrics']['errors'] == 0
    assert len(v['ocr_track']['states']) == v['ocr_metrics']['ocr_calls'] > 0
    assert v['timeline_frames'] and v['review_sheets']
    for sheet in v['review_sheets']:
        assert sheet['frame_ids'] and sheet['ocr_chunks'] and sheet['asr_chunks']
        assert sheet['asr_completion_status'] == 'completed'
        with Image.open(root / sheet['asset_rel']) as opened:
            opened.load()
            assert min(opened.size) > 0
    frame_hashes = set()
    for frame in v['timeline_frames']:
        frame_hashes.add(hashlib.sha256((root / frame['asset_rel']).read_bytes()).hexdigest())
        with Image.open(root / frame['asset_rel']) as opened:
            opened.load()
            assert min(opened.size) > 0
    assert video['evidence_index']['asr_raw'] and video['evidence_index']['timeline_frames']
    for audit in audits:
        assert audit['desc'] == '精采原文' and audit['audit_completion_status'] == 'completed'
        assert len(audit['comments']) == 3
        assert all(c['audit_status'] == 'completed' for c in audit['comments'])
        media = [m for c in audit['comments'] for m in c.get('media_audits', [])]
        assert len(media) == 2
        assert sorted(len(m.get('frames', [])) for m in media) == [1, 9]
        for m in media:
            assert m['audit_status'] == 'completed' and m['attempts_used'] == 1
            assert m['resource_id'] == m['response']['resource_id']
            assert m['input_hash'] and m['model_metadata']['finish_reason'] == 'stop'
    snapshot = report_store.load_immutable_snapshot(run.report_version_id)
    coverage = snapshot_comment_coverage(post.payload for post in snapshot.posts)
    assert (coverage['total'], coverage['completed'], coverage['failed']) == (6, 6, 0), coverage
    for post in snapshot.posts:
        source = post.payload['source_content']
        assert source['desc'] == '精采原文'
        assert source['image_analyses'] or source['video_results']
    with closing(sqlite3.connect(report_store.db_path)) as db:
        versions = db.execute('SELECT v.id,v.generation_run_id,v.source_snapshot_id FROM report_versions v JOIN reports r ON r.id=v.report_id WHERE r.task_id=?', (run.job_id,)).fetchall()
        assert len(versions) == 1 and versions[0][0] == run.report_version_id
        binding = adapter.creation_store.get_report_binding(run.id)
        assert versions[0][1] == binding.r31_run_id and versions[0][2]
        assert db.execute('SELECT task_id FROM report_generation_runs WHERE id=?', (binding.r31_run_id,)).fetchone()[0] == run.job_id
        assert db.execute('SELECT count(*) FROM report_provider_exchanges WHERE report_version_id=?', (run.report_version_id,)).fetchone()[0] == 0
    with closing(sqlite3.connect(adapter.creation_store.db_path)) as db:
        admission = db.execute('SELECT owner_id,state,report_version_id FROM task_admissions WHERE job_id=?', (run.job_id,)).fetchone()
        assert admission == (run.owner_principal, 'SUCCEEDED', run.report_version_id), admission
    # The real result query applies ownership in SQL; positive and negative probes.
    visible = adapter.audit_result_store.list_results(job_id=run.job_id, owner_user_id=run.owner_principal)
    assert visible['total'] == 2
    assert adapter.audit_result_store.list_results(job_id=run.job_id, owner_user_id='different-owner')['total'] == 0
    return dict(posts=2, comments=6, comment_media=4, video_frames=len(v['timeline_frames']),
        video_sheets=len(v['review_sheets']), ocr_calls=1+v['ocr_metrics']['ocr_calls'],
        ocr_unique_inputs=1+len(frame_hashes),
        asr_raw=str(raw), coverage=coverage, report_provider_calls=0,
        timeline_frames=v['timeline_frames'], review_sheets=v['review_sheets'])


def assert_request_and_capacity_evidence(results, case, output):
    timelines = [event for result in results for event in result['requests_timeline']]
    starts, policies = {}, {}
    reserves, releases = set(), set()
    for event in timelines:
        if event['event'] == 'reserve':
            for scope, value in event['scopes'].items():
                assert value['active'] <= value['policy'][2] == 1
                starts.setdefault(scope, set()).update(value['starts'])
                policies[scope] = value['policy']
            reserves.update(event['result']['scope_tokens'].values())
        else:
            releases.update(event['tokens'].values())
    assert reserves and reserves <= releases, (reserves-releases)
    assert policies['dy'][:3] == [2., 30, 1]
    intervals = {}
    for scope, values in starts.items():
        ordered = sorted(values)
        deltas = [b-a for a,b in zip(ordered, ordered[1:])]
        if deltas:
            assert min(deltas)+.001 >= policies[scope][0], (scope, min(deltas), policies[scope])
        intervals[scope] = dict(count=len(ordered), minimum=min(deltas) if deltas else None, policy=policies[scope])
    if case == 'slow':
        account_scopes = [v for k,v in intervals.items() if k.startswith('dy:account:')]
        assert account_scopes and all(v['policy'][0] == 9 and v['minimum'] >= 8.999 for v in account_scopes)
    active, peak, waits = set(), 0, 0
    for event in sorted([e for r in results for e in r['capacity']], key=lambda x:x['at']):
        if event['event'] == 'acquire':
            assert event['bundle'] not in active
            active.add(event['bundle'])
            peak = max(peak, len(active))
            assert peak <= 2
        elif event['event'] == 'release':
            assert event['bundle'] in active, event
            active.remove(event['bundle'])
        else:
            waits += 1
    assert not active
    if len(results) == 3:
        assert peak == 2
    summary = dict(intervals=intervals, scope_token_count=len(reserves), released_token_count=len(releases),
        exit_peak=peak, physical_exit_waits=waits,
        media_http_calls=sum(o['kind']=='media_http' and o['event']=='start' for r in results for o in r['observations']))
    (output / 'time-series-summary.json').write_text(json.dumps(summary, indent=2))
    return summary


def assert_recovery_and_isolation(results, runs, accounts, stack, adapter, case, output):
    from backend.investigation_creation.errors import PrincipalAccessDeniedError
    from backend.application_auth.store import AuthStore
    auth = AuthStore(stack['creation_store'].db_path)
    summary = []
    for run in runs:
        observed = next(r for r in results if r['run'] == run.id)
        published = stack['creation_store'].get_run_for_worker(run.id)
        for other in runs:
            if other.id != run.id:
                with pytest.raises(PrincipalAccessDeniedError):
                    stack['creation_store'].get_run(run.id, principal=other.owner_principal)
                assert adapter.audit_result_store.list_results(job_id=published.job_id, owner_user_id=other.owner_principal)['total'] == 0
        with closing(sqlite3.connect(stack['creation_store'].db_path)) as db:
            state = json.loads(db.execute('SELECT state FROM collection_recovery_runs WHERE run_id=?', (run.id,)).fetchone()[0])
        allowed = auth.owned_crawler_account_ids(run.owner_principal)
        assert set(state['plan']['eligible_accounts']) == set(allowed)
        assert state['plan']['wait_limit_ms'] == 3600000 and state['plan']['short_retry_limit'] == 2
        assert state['launch_limit'] == state['plan']['work_units'] * len(allowed) * 3
        assert all(x['account'] in allowed for x in observed['protocol_reads'])
        assert len({x['attempt'] for x in observed['protocol_reads']}) == len(observed['protocol_reads'])
        successful = [a for a in state['attempts'].values() if a['status'] == 'settled']
        if published.status.value == 'PUBLISHED':
            target_rotation = case == 'rotation' and run.id == runs[0].id
            assert len(state['attempts']) == (5 if target_rotation else 4)
            assert len(successful) == len(state['attempts'])
            assert state['launches'] == len(state['attempts'])
            assert state['auth_failures'] == (1 if target_rotation else 0)
            assert len({x['account'] for x in observed['protocol_reads']}) == (2 if target_rotation else 1)
            assert [x['phase'] for x in observed['protocol_reads']] == (
                ['search', 'detail', 'search', 'search', 'detail'] if target_rotation
                else ['search', 'detail', 'search', 'detail'])
            for account in allowed:
                assert not adapter.crawler_account_store.pending_account_operations(account)
        else:
            assert case == 'unknown' and run.id == runs[0].id
            assert state['launches'] == 3 and len(state['attempts']) == 3
            assert [x['phase'] for x in observed['protocol_reads']] == ['search', 'detail', 'search']
            assert len({x['account'] for x in observed['protocol_reads']}) == 1
            assert len(successful) == 2 and not published.report_version_id
        summary.append(dict(run=run.id, status=published.status.value, plan=state['plan'],
            launches=state['launches'], auth_failures=state['auth_failures'],
            attempt_count=len(state['attempts']), settled=len(successful), report_version=published.report_version_id))
    with adapter.crawler_account_store._connect() as db:
        assert db.execute("SELECT count(*) FROM crawler_route_admissions WHERE state='active'").fetchone()[0] == 0
    from backend.audit_agent.config import settings
    with closing(sqlite3.connect(settings.request_scheduler_db)) as db:
        assert db.execute('SELECT count(*) FROM request_scheduler_leases').fetchone()[0] == 0
    (output / 'recovery-isolation.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2))


def finish_observed_unknown(output, runs, worker, adapter, monkeypatch):
    """Stop only after observed native UNKNOWN safety wait; never claim auto recovery."""
    target = runs[0]
    waits = [json.loads(line) for path in output.glob('live-wait-*.jsonl')
        for line in path.read_text().splitlines() if line]
    waits = [event for event in waits if event['run'] == target.id
        and event['reason'] in {'read_result_unknown', 'reconcile_original_attempt',
            'original_read_reconciliation_required', 'read_safe_end_unconfirmed',
            'original_operation_pending'}]
    if not waits:
        return False
    initial = min(event['at'] for event in waits)
    if time.monotonic() - initial < 60:
        return False
    if not all(worker.store.get_run_for_worker(run.id).status.value == 'PUBLISHED' for run in runs[1:]):
        return False
    live = worker.store.get_run_for_worker(target.id)
    assert live.status.value != 'PUBLISHED' and not live.report_version_id
    with closing(sqlite3.connect(worker.store.db_path)) as db:
        state = json.loads(db.execute('SELECT state FROM collection_recovery_runs WHERE run_id=?', (target.id,)).fetchone()[0])
    assert state['launches'] == len(state['attempts']) == 3
    assert state['plan']['wait_limit_ms'] == 3600000
    assert sum(attempt['status'] == 'settled' for attempt in state['attempts'].values()) == 2
    wrapped_unknown = None
    if any(event['reason'] == 'original_operation_pending' for event in waits):
        from backend.audit_agent.config import settings
        pending = [(key, value) for key, value in state['attempts'].items() if value['status'] != 'settled']
        assert len(pending) == 1
        attempt_id, attempt = pending[0]
        assert attempt['sequence'] == 3 and attempt['phase'] == 'search' and not attempt.get('read_result')
        job_root = settings.outputs_dir / live.job_id
        attempt_root = job_root / 'crawler/ordinary_recovery/reads' / attempt_id
        diagnostics = list(attempt_root.glob('crawler_attempts/*/diagnostic.json'))
        assert len(diagnostics) == 1
        diagnostic = json.loads(diagnostics[0].read_text())
        assert diagnostic['returncode'] == 0 and diagnostic['read_receipt'] is None
        assert diagnostic['read_drained'] is True
        assert diagnostic['route']['child_active'] is False
        assert diagnostic['route']['has_route_error'] is False
        assert diagnostic['route']['account_risk_recorded'] is False
        assert not diagnostic.get('archive_errors') and not diagnostic['stderr_markers']
        assert diagnostic['exceptions'] and all(error['type'] == 'CrawlerReadError'
            and error['role'] in {'primary', 'before_outer_cleanup', 'propagated'}
            for error in diagnostic['exceptions'])
        consumed = [json.loads(line.removeprefix('OFFLINE_REQUEST_CONSUMED '))
            for line in diagnostics[0].with_name('mediacrawler_stdout.log').read_text().splitlines()
            if line.startswith('OFFLINE_REQUEST_CONSUMED ')]
        assert len(consumed) == 1
        assert consumed[0]['identity'] == dict(account_id=attempt['account_id'], attempt_id=attempt_id,
            operation_token=attempt['account_operation_token'], payload_hash=attempt['payload_hash'], phase='search')
        assert consumed[0]['route'] == attempt['route_id'] and consumed[0]['phase'] == 'search'
        with closing(sqlite3.connect(settings.request_scheduler_db)) as db:
            route = db.execute('SELECT account_id,state,child_pgid FROM route_operations WHERE operation_id=?',
                (attempt['route_id'],)).fetchone()
        assert route == (attempt['account_id'], 'ended', consumed[0]['pid'])
        failures = [json.loads(path.read_text()) for path in (job_root / 'collection_failures').glob('*.json')]
        assert len(failures) == 1 and failures[0]['job_id'] == live.job_id
        chain = failures[0]['exception_chain']
        assert chain[0].get('reason') == 'original_operation_pending'
        assert chain[-1].get('reason') == 'read_result_unknown'
        assert all(error['error_type'] in {'RecoveryDeferred', 'AccountOperationPending'} for error in chain)
        assert all(error.get('reason') in {None, 'original_operation_pending', 'read_result_unknown'} for error in chain)
        assert not any(frame['file'].endswith('/crawler_route.py') for error in chain for frame in error['stack_frames'])
        wrapped_unknown = dict(attempt_id=attempt_id, diagnostic_path=str(diagnostics[0]),
            diagnostic=diagnostic, consumed=consumed[0], ended_route=route, original_failure=failures[0])
    reads = [json.loads(line) for path in output.glob('live-reads-*.jsonl')
        for line in path.read_text().splitlines() if line]
    reads = [event for event in reads if event['account'] == state['plan']['eligible_accounts'][0]]
    assert [event['phase'] for event in reads] == ['search', 'detail', 'search']
    beats = [json.loads(line) for path in output.glob('live-heartbeats-*.jsonl')
        for line in path.read_text().splitlines() if line]
    beats = [beat for beat in beats if beat['run'] == target.id and beat['at'] >= initial]
    assert len(beats) >= 2
    with adapter.crawler_account_store._connect() as db:
        operations = [dict(row) for row in db.execute('SELECT * FROM crawler_account_operations WHERE account_id=?',
            (state['plan']['eligible_accounts'][0],))]
    frozen = dict(run=target.id, job=live.job_id, owner=live.owner_principal,
        claim_hash=hashlib.sha256(live.claim_token.encode()).hexdigest(), state=state,
        account_operations=operations, reads=reads, heartbeats=beats, waits=waits,
        wrapped_unknown=wrapped_unknown,
        observed_seconds=time.monotonic()-initial, cleanup='synthetic owner formal stop_all; not automatic UNKNOWN settlement')
    (output / 'unknown-before-user-stop.json').write_text(json.dumps(frozen, ensure_ascii=False, indent=2))
    from backend import main
    from backend.application_auth.store import AuthStore
    from backend.application_auth.service import ApplicationAuthService
    from backend.investigation_creation.principal import Principal
    from fastapi import BackgroundTasks
    monkeypatch.setattr(main, 'job_store', adapter.job_store)
    monkeypatch.setattr(main, 'ingestion_store', adapter.ingestion_store)
    monkeypatch.setattr(main, 'investigation_creation_store', worker.store)
    monkeypatch.setattr(main, 'auth_service', ApplicationAuthService(AuthStore(worker.store.db_path)))
    monkeypatch.setattr(main, 'enrich_job', lambda value: value)
    background = BackgroundTasks()
    response = main.control_job(live.job_id, main.JobControlRequest(action='stop_all'), background,
        principal=Principal(live.owner_principal), idempotency_key='isolated-unknown-cleanup')
    assert not background.tasks
    (output / 'unknown-user-stop.json').write_text(json.dumps(dict(status=response['status'], at=time.monotonic())))
    # Cancellation fences wait_for_resume; the Worker can return INTERRUPTED.
    # Scheduler then reacquires a NEW execution lock and release_stopped writes
    # the authoritative DB terminal projection. Observe that complete combination.
    deadline = time.monotonic() + 45
    while True:
        stopped = worker.store.get_run_for_worker(target.id)
        admission = worker.store.admission.for_task(target.id)
        job = adapter.job_store.get(live.job_id)
        terminal = (stopped.status.value, stopped.error_code,
            admission['state'], admission['decision'], admission['queue_state'],
            job['status'], job['crawl_status'], job['analysis_status'])
        if terminal == ('FAILED', 'cancelled', 'RELEASED', 'CANCELLED', 'DONE',
                'stopped', 'stopped', 'stopped'):
            break
        assert time.monotonic() < deadline, terminal
        time.sleep(.1)
    assert not stopped.report_version_id
    with closing(sqlite3.connect(worker.store.db_path)) as db:
        after = json.loads(db.execute('SELECT state FROM collection_recovery_runs WHERE run_id=?', (target.id,)).fetchone()[0])
    assert after['plan'] == state['plan'] and after['launches'] == state['launches'] == 3
    assert after['attempts'] == state['attempts'], 'Owner stop must not reconcile UNKNOWN or replay READ'
    assert adapter.crawler_account_store.pending_account_operations(state['plan']['eligible_accounts'][0])
    after_reads = [json.loads(line) for path in output.glob('live-reads-*.jsonl')
        for line in path.read_text().splitlines() if line]
    assert [event for event in after_reads if event['account'] == state['plan']['eligible_accounts'][0]] == reads
    (output / 'unknown-after-user-stop.json').write_text(json.dumps(dict(run=stopped.id,
        job=stopped.job_id, owner=stopped.owner_principal, status=stopped.status.value,
        error_code=stopped.error_code, admission_state=admission['state'],
        admission_decision=admission['decision'], admission_queue_state=admission['queue_state'],
        job_status=job['status'], crawl_status=job['crawl_status'], analysis_status=job['analysis_status'],
        status_source='persisted Run after scheduler reconciliation; Worker return is in lane payload',
        report_version=stopped.report_version_id, state=after,
        cleanup='explicit synthetic-owner action; original UNKNOWN remains pending'), ensure_ascii=False, indent=2))
    return True
