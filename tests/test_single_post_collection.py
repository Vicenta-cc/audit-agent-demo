"""Single-post collection through the real account pool and durable READ ledger."""
from contextlib import contextmanager
from dataclasses import asdict
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_on_demand_accounts import pool_setup
from tests.test_collection_recovery_runner import setup
from tests.test_triage_media_readiness import real_video
from backend.audit_agent import pipeline as module
from backend.audit_agent.collection_recovery_runner import RecoveryDeferred
from backend.audit_agent.crawler_adapter import CrawlOutput, CrawlerCollectionIncompleteError
from backend.audit_agent.crawler_read_operation import current_read_operation, CrawlerReadError


POST = '7480000000000000001'
URL = 'https://www.douyin.com/video/' + POST


@pytest.fixture
def single(setup, tmp_path, monkeypatch):
    s = setup
    s.events, s.kwargs, s.failures = [], [], []
    s.stop_checker = lambda: False
    s.runner.root = (tmp_path / 'crawl' / 'recovery').resolve()
    s.runner.root.mkdir(parents=True)
    monkeypatch.setattr(module.settings, 'app_auth_mode', 'disabled')
    s.item = dict(aweme_id=POST, aweme_type=0, video_download_url='https://offline.invalid/video.mp4', source_keyword='')
    s.comments = [dict(aweme_id=POST, comment_id='c1', content='first evidence')]
    s.platform, s.count = 'dy', 1
    s.contract = dict(crawl_mode='detail', platform='dy', post_url=URL, content_key=POST,
        max_total_notes=1, detail_comments=2, collect_comments=True, collect_media=True,
        get_sub_comment=False, crawler_concurrency=1, max_items_per_minute=5)
    s.request = SimpleNamespace(crawl_mode='detail', platform='dy', post_url=URL,
        max_notes=1, max_total_notes=1, analyze_limit=1, max_comments=2,
        collect_comments=True, collect_media=True, get_sub_comment=False,
        max_concurrency=1, max_items_per_minute=5)

    @contextmanager
    def route(account_id):
        s.events.append(('open', account_id))
        with s.route(account_id) as value:
            yield value
        s.events.append(('close', account_id))
    s.runner.route_factory = route

    class Crawler:
        def run_search(self, **kwargs):
            pytest.fail('single-post collection must never search')

        def run_detail(self, platform, content_id, **kwargs):
            assert platform == 'dy' and content_id == POST
            assert kwargs['stream_items'] is False and kwargs['content_callback'] is None
            account = kwargs['account_id']
            s.calls.append((account, content_id))
            s.kwargs.append(kwargs)
            s.events.append(('read', account))
            operation = current_read_operation()
            assert operation.identity.account_id == account
            operation.environment(account)
            kind = s.failures.pop(0) if s.failures else 'empty'
            record = dict(version=1, identity=asdict(operation.identity),
                status='success' if kind == 'empty' else 'failed', kind=kind,
                scope='unknown' if kind in {'empty', 'empty_output'} else 'account',
                code={'empty': 'READ_COMPLETE', 'auth_invalid': 'ACCOUNT_AUTH_INVALID',
                      'verification': 'PLATFORM_VERIFICATION_REQUIRED',
                      'empty_output': 'COLLECTION_EMPTY_OUTPUT'}[kind],
                cleanup_complete=True, producer_phase='detail', internal_startup_retries=0, effect='read')
            os.write(operation.pass_fds[0], json.dumps(record).encode())
            operation.capture_after_drain()
            operation._adapter_returned = True
            if kind != 'empty':
                raise CrawlerReadError(operation)
            directory = Path(kwargs['save_root']) / 'detail_attempts' / 'exact'
            directory.mkdir(parents=True, exist_ok=True)
            if getattr(s, 'video_bytes', None) is not None:
                video = directory / 'douyin' / 'videos' / POST / 'video.mp4'
                video.parent.mkdir(parents=True)
                video.write_bytes(s.video_bytes)
            return CrawlOutput(s.platform, [dict(s.item) for _ in range(s.count)], list(s.comments), directory)

    class Ingestion:
        def analyzed_content_keys(self, *args):
            pytest.fail('single-post entry must not skip globally analyzed posts')
    p = module.AuditPipeline.__new__(module.AuditPipeline)
    p.job_id, p.crawler, p.ingestion = 'job', Crawler(), Ingestion()
    p._execution_health = s.health
    s.pipeline = p
    def prepare(output, **kwargs):
        account = kwargs['route'].snapshot.operation_id.removeprefix('route-')
        assert s.events[-1] == ('read', account)
        s.events.append(('media', account))
        if not kwargs['collect_media'] or getattr(s, 'real_media', False):
            return module.AuditPipeline._prepare_triage_delivery(p, output, **kwargs)
        from backend.audit_agent.scoped_selection import digest
        item = output.contents[0]
        item['media_ready'] = True
        item['triage_media_binding'] = dict(job_id=p.job_id, platform='dy', content_key=POST,
            content_digest=digest(item), source_dir=str(Path(output.output_dir).relative_to(kwargs['root'])))
    p._prepare_triage_delivery = prepare
    monkeypatch.setattr(module.job_store, 'log', lambda *args, **kwargs: None)
    s.invoke = lambda: p._run_single_post(request=s.request, save_root=tmp_path/'crawl',
        recovery_runner=s.runner, recovery_contract=s.contract,
        stop_checker=s.stop_checker, started_callback=None, progress_callback=None)
    return s


@pytest.mark.parametrize('kind', ['auth_invalid', 'verification', 'empty_output'])
@pytest.mark.parametrize('collect_media', [True, False])
def test_failover_keeps_target_and_replays_completed_receipt(single, kind, collect_media):
    s = single
    s.request.collect_media = s.contract['collect_media'] = collect_media
    s.failures = [kind, kind]
    result = s.invoke()
    assert len(result.contents) == 1 and result.contents[0]['aweme_id'] == POST
    assert result.comments == s.comments
    assert len(s.calls) == 3 and {key for _, key in s.calls} == {POST}
    assert s.invoke().contents == result.contents
    assert len(s.calls) == 3
    assert s.events[-3:] == [('read', s.calls[-1][0]), ('media', s.calls[-1][0]), ('close', s.calls[-1][0])]
    for kwargs in s.kwargs:
        assert kwargs['source_keyword'] == ''
        assert kwargs['max_comments'] == 2 and kwargs['max_concurrency'] == 1
        assert kwargs['max_items_per_minute'] == 5
        assert kwargs['collect_comments'] and kwargs['collect_media'] is collect_media
        assert kwargs['get_sub_comment'] is False


@pytest.mark.parametrize('invalid', ['platform', 'multiple', 'target', 'keyword', 'comment',
    'image', 'image_url', 'unknown_type', 'missing_type', 'missing_video'])
@pytest.mark.parametrize('collect_media', [True, False])
def test_invalid_result_never_prepares_or_delivers(single, invalid, collect_media):
    s = single
    s.request.collect_media = s.contract['collect_media'] = collect_media
    if invalid == 'platform': s.platform = 'xhs'
    elif invalid == 'multiple': s.count = 2
    elif invalid == 'target': s.item['aweme_id'] = '7480000000000000002'
    elif invalid == 'keyword': s.item['source_keyword'] = 'unrelated search'
    elif invalid == 'comment': s.comments[0]['aweme_id'] = '7480000000000000002'
    elif invalid == 'image': s.item['aweme_type'] = 68
    elif invalid == 'image_url': s.item['note_download_url'] = 'https://offline.invalid/image.jpg'
    elif invalid == 'unknown_type': s.item['aweme_type'] = 999
    elif invalid == 'missing_type': s.item.pop('aweme_type')
    elif invalid == 'missing_video': s.item.pop('video_download_url')
    with pytest.raises((CrawlerCollectionIncompleteError, RecoveryDeferred, ValueError)):
        s.invoke()
    assert not any(event == 'media' for event, _ in s.events)


def test_runner_is_required_before_any_read(single):
    s = single
    s.runner = None
    with pytest.raises((ValueError, RuntimeError)):
        s.invoke()
    assert not s.calls


def test_single_post_logs_attempts_and_validated_completion_without_replaying_crawl(single, monkeypatch):
    s = single
    logs = []
    monkeypatch.setattr(module.job_store, 'log', lambda job, message, **kw: logs.append((message, kw)))
    s.failures = ['empty_output']
    s.invoke()
    assert [text for text, _ in logs if '采集尝试' in text] == [
        '单帖采集：开始本轮第 1 次详情采集尝试',
        '单帖采集：开始本轮第 2 次详情采集尝试',
    ]
    assert '本次取得 1 条评论' in logs[-1][0]
    assert '等待后续审核' in logs[-1][0]
    assert all(options['stage'] == 'crawl' for _, options in logs)
    assert all(callable(kw['status_callback']) for kw in s.kwargs)
    before = len(s.calls)
    logs.clear()
    s.invoke()
    assert len(s.calls) == before
    assert len(logs) == 1 and '证据校验完成' in logs[0][0]


def test_invalid_single_post_does_not_log_collection_success(single, monkeypatch):
    logs = []
    monkeypatch.setattr(module.job_store, 'log', lambda job, message, **kw: logs.append(message))
    single.item['aweme_type'] = 68
    with pytest.raises(CrawlerCollectionIncompleteError):
        single.invoke()
    assert not any('证据校验完成' in text for text in logs)


def test_progress_log_failure_does_not_retry_successful_read(single, monkeypatch):
    def unavailable(*args, **kwargs):
        raise OSError('diagnostic write unavailable')
    monkeypatch.setattr(module.job_store, 'log', unavailable)
    assert len(single.invoke().contents) == 1
    assert len(single.calls) == 1


@pytest.mark.parametrize('field,value', [('post_url', URL + '2'), ('max_comments', 3),
    ('collect_media', False), ('get_sub_comment', True), ('max_concurrency', 2)])
def test_mutated_request_cannot_change_frozen_work(single, field, value):
    s = single
    setattr(s.request, field, value)
    with pytest.raises((ValueError, RuntimeError)):
        s.invoke()
    assert not s.calls


def test_reused_output_is_validated_again_before_return(single, monkeypatch):
    s = single
    s.invoke()
    original_read = s.runner.read
    def replay(*args, **kwargs):
        output = original_read(*args, **kwargs)
        output.comments = [dict(aweme_id='7480000000000000002', comment_id='foreign')]
        return output
    monkeypatch.setattr(s.runner, 'read', replay)
    with pytest.raises((CrawlerCollectionIncompleteError, ValueError)):
        s.invoke()
    assert len(s.calls) == 1
    assert sum(event == 'media' for event, _ in s.events) == 1


def test_real_media_preparation_and_ingestion_preserve_independent_job_evidence(tmp_path, monkeypatch):
    from backend.audit_agent.ingestion import IngestionStore
    monkeypatch.setattr(module.settings, 'app_auth_mode', 'disabled')
    def unexpected_download(*args, **kwargs):
        pytest.fail('media disabled must never download')
    monkeypatch.setattr(module, 'download_url_with_error', unexpected_download)
    store = IngestionStore(tmp_path / 'ingestion.db')
    raw_items = tmp_path / 'raw'
    snapshots = []
    for job_id, comment in [('first-job', 'first evidence'), ('second-job', 'second evidence')]:
        pipeline = module.AuditPipeline.__new__(module.AuditPipeline)
        pipeline.job_id = job_id
        root = tmp_path / job_id / 'crawler'
        attempt_root = root / 'read' / 'detail_attempts' / 'exact'
        attempt_root.mkdir(parents=True)
        output = CrawlOutput('dy', [dict(aweme_id=POST, aweme_type=0, source_keyword='',
            video_download_url='https://offline.invalid/video.mp4')],
            [dict(aweme_id=POST, comment_id=job_id, content=comment)], attempt_root)
        pipeline._prepare_triage_delivery(output, root=root, save_root=root / 'read',
            collect_media=False, route=object(), stop_checker=lambda: False)
        assert output.contents[0]['triage_media_binding']['job_id'] == job_id
        batch = tmp_path / (job_id + '.json')
        batch.write_text(json.dumps(dict(task_id=job_id, platform='dy', keyword='',
            items=output.contents, comments=output.comments)))
        queued = store.ingest_batch(batch, raw_items)
        assert len(queued) == 1 and queued[0]['should_analyze']
        assert queued[0]['comments'] == output.comments
        path = Path(queued[0]['raw_item_path'])
        snapshots.append((path, path.read_bytes()))
    assert snapshots[0][0] != snapshots[1][0]
    assert snapshots[0][0].read_bytes() == snapshots[0][1]
    assert store.refs_for_task('first-job')[0]['comments'][0]['content'] == 'first evidence'
    assert store.refs_for_task('second-job')[0]['comments'][0]['content'] == 'second evidence'


@pytest.mark.parametrize('unexpected_comments', [False, True])
def test_disabled_comments_respects_frozen_scope(single, unexpected_comments):
    s = single
    s.request.collect_comments = s.contract['collect_comments'] = False
    s.request.collect_media = s.contract['collect_media'] = False
    if unexpected_comments:
        with pytest.raises((CrawlerCollectionIncompleteError, RecoveryDeferred)):
            s.invoke()
        assert not any(event == 'media' for event, _ in s.events)
    else:
        s.comments = []
        assert s.invoke().comments == []
        assert s.kwargs[0]['collect_comments'] is False


def test_real_video_prepared_inside_route_and_replayed_without_download(single, real_video, monkeypatch):
    from backend.audit_agent.geographic_media import TriageMediaReadiness
    s = single
    ffmpeg, video = real_video
    s.real_media, s.video_bytes = True, video.read_bytes()
    s.pipeline.audio = SimpleNamespace(_resolve_ffmpeg=lambda: ffmpeg)
    monkeypatch.setattr(module.settings, 'analysis_media_scope', 'all')
    def forbidden_download(*args, **kwargs):
        pytest.fail('complete exact-attempt video must be reused without download')
    monkeypatch.setattr(module, 'download_url_with_error', forbidden_download)
    output = s.invoke()
    item = output.contents[0]
    binding = TriageMediaReadiness.validate_item_binding(item, s.pipeline.job_id, 'dy', POST)
    root = s.runner.root.parent
    ready = TriageMediaReadiness(root).load(binding,
        **s.pipeline._geographic_media_policy(item, 'dy', True))
    assert len(ready['videos']) == 1 and Path(ready['videos'][0]).read_bytes() == s.video_bytes
    assert Path(ready['videos'][0]).is_relative_to(output.output_dir)
    assert s.events[-3:] == [('read', s.calls[0][0]), ('media', s.calls[0][0]), ('close', s.calls[0][0])]
    assert s.invoke().contents == output.contents and len(s.calls) == 1


@pytest.mark.parametrize('invalid_video', [None, b'not a decodable mp4'])
def test_unready_video_cannot_publish_success_or_issue_another_read(single, real_video, monkeypatch, invalid_video):
    s = single
    ffmpeg, _ = real_video
    s.real_media, s.video_bytes = True, invalid_video
    s.pipeline.audio = SimpleNamespace(_resolve_ffmpeg=lambda: ffmpeg)
    monkeypatch.setattr(module.settings, 'analysis_media_scope', 'all')
    monkeypatch.setattr(module.job_store, 'get', lambda _: {'owner_user_id': 'owner'})
    downloads = []
    def unavailable(url, target, **kwargs):
        downloads.append(url)
        raise OSError('offline video unavailable')
    monkeypatch.setattr(module, 'download_url_with_error', unavailable)
    for _ in range(2):
        with pytest.raises(RecoveryDeferred):
            s.invoke()
    assert len(s.calls) == 1 and len(downloads) == 1
    attempt, = s.recovery.snapshot()['attempts'].values()
    assert attempt['status'] == 'pending'
    assert not list(s.runner.root.parent.rglob('detail_completed/*.json'))


def test_cancel_after_completed_read_prevents_return_and_replay_never_reads_again(single):
    s = single
    s.stop_checker = lambda: any(event == 'close' for event, _ in s.events)
    for _ in range(2):
        with pytest.raises(RecoveryDeferred) as stopped:
            s.invoke()
        assert stopped.value.reason == 'collection_stop_requested'
    assert len(s.calls) == 1


def test_lost_claim_before_runner_read_never_launches(single):
    from backend.investigation_creation.errors import LeaseLostError
    s = single
    def lost_claim():
        raise LeaseLostError('claim no longer owned')
    s.runner.check = lost_claim
    for _ in range(2):
        with pytest.raises(LeaseLostError):
            s.invoke()
    assert not s.calls and s.recovery.snapshot()['launches'] == 0


@pytest.mark.parametrize('metadata', ['image', 'unknown', 'missing_type', 'missing_video', 'gallery_conflict'])
@pytest.mark.parametrize('collect_media', [True, False])
def test_unsupported_video_metadata_settles_read_and_rejects_reconciled_replay(single, metadata, collect_media):
    s = single
    s.request.collect_media = s.contract['collect_media'] = collect_media
    if metadata == 'image':
        s.item['aweme_type'] = 68
    elif metadata == 'unknown':
        s.item['aweme_type'] = 999
    elif metadata == 'missing_type':
        s.item.pop('aweme_type')
    elif metadata == 'missing_video':
        s.item.pop('video_download_url')
    else:
        s.item['note_download_url'] = 'https://offline.invalid/gallery.jpg'
    with pytest.raises(CrawlerCollectionIncompleteError) as first:
        s.invoke()
    s.runner.reconcile()
    with pytest.raises(CrawlerCollectionIncompleteError) as replay:
        s.invoke()
    assert str(first.value) == str(replay.value)
    assert len(s.calls) == 1
    attempt, = s.recovery.snapshot()['attempts'].values()
    assert attempt['status'] == 'settled'
    assert all(not s.accounts.pending_account_operations(account) for account in s.ids)
    assert not any(event == 'media' for event, _ in s.events)
    assert not list(s.runner.root.parent.rglob('detail_completed/*.json'))
