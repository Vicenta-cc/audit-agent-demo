from __future__ import annotations

import json
from pathlib import Path
import pytest

from backend.audit_agent.crawler_adapter import CrawlOutput, MediaCrawlerAdapter, CrawlerCollectionIncompleteError, CrawlerMediaDownloadError
from backend.audit_agent.ingestion import IngestionStore


@pytest.mark.parametrize("cursor,ids", [("", ["777", "888"]), ("next", [])])
def test_creator_page_read_accepts_only_snapshot_and_disables_detail_collection(tmp_path, monkeypatch, cursor, ids):
    from backend.audit_agent.crawler_read_operation import bind_read_operation
    adapter = MediaCrawlerAdapter()
    page = dict(version=1, creator_id="MS4w-test", cursor=cursor,
                next_cursor="", exhausted=True, ids=ids)

    def collect(**kw):
        command = kw['command']
        assert command[command.index('--type') + 1] == 'creator'
        assert command[command.index('--dy_creator_resume_cursor') + 1] == cursor
        for flag in ('--get_comment', '--get_sub_comment', '--get_media', '--stream_items'):
            assert command[command.index(flag) + 1] == 'false'
        assert kw['content_callback'] is None
        status = kw['save_root'] / 'douyin' / 'collection_status'
        status.mkdir(parents=True)
        (status / 'spool-run_creator-page.json').write_text(json.dumps(page))
        return CrawlOutput('dy', [], [], kw['save_root'])

    monkeypatch.setattr(adapter, '_run_command', collect)
    with bind_read_operation(operation_token='op', account_id='a', phase='creator',
                             attempt_id='attempt', payload_hash='hash'):
        output = adapter.run_creator('dy', 'https://www.douyin.com/user/MS4w-test',
            10, 0, 1, 5, False, tmp_path, collect_comments=False, collect_media=False,
            resume_cursor=cursor)
    assert output.creator_page == page and output.contents == []


@pytest.mark.parametrize('damage', ['missing', 'duplicate', 'symlink', 'foreign', 'cursor',
                                  'repeat_id', 'invalid_id', 'nonadvancing', 'detail_rows'])
def test_creator_page_read_rejects_unconfirmed_output(tmp_path, monkeypatch, damage):
    from backend.audit_agent.crawler_read_operation import bind_read_operation
    adapter = MediaCrawlerAdapter()

    def collect(**kw):
        status = kw['save_root'] / 'douyin' / 'collection_status'
        status.mkdir(parents=True)
        page = dict(version=1, creator_id='creator', cursor='', next_cursor='', exhausted=True, ids=['777'])
        if damage == 'foreign':
            page['creator_id'] = 'another'
        if damage == 'cursor':
            page['cursor'] = 'stale'
        if damage == 'repeat_id':
            page['ids'] *= 2
        if damage == 'invalid_id':
            page['ids'] = ['../foreign']
        if damage == 'nonadvancing':
            page['exhausted'] = False
        artifact = status / 'creator-page.json'
        if damage != 'missing':
            artifact.write_text(json.dumps(page))
        if damage == 'duplicate':
            (status / 'second_creator-page.json').write_text(json.dumps(page))
        if damage == 'symlink':
            artifact.rename(status / 'target.json')
            artifact.symlink_to(status / 'target.json')
        return CrawlOutput('dy', [{'aweme_id': '777'}] if damage == 'detail_rows' else [], [], kw['save_root'])

    monkeypatch.setattr(adapter, '_run_command', collect)
    with bind_read_operation(operation_token='op', account_id='a', phase='creator',
                             attempt_id='attempt', payload_hash='hash'):
        with pytest.raises(CrawlerCollectionIncompleteError):
            adapter.run_creator('dy', 'creator', 10, 0, 1, 5, False, tmp_path,
                                collect_comments=False, collect_media=False)


@pytest.mark.parametrize('options', [dict(collect_comments=True), dict(collect_media=True),
                                    dict(stream_items=True), dict(content_callback=lambda *a: None),
                                    dict(committed_ids=set()), dict(commit_page=lambda *a: None)])
def test_creator_page_read_rejects_business_side_effects(tmp_path, options):
    from backend.audit_agent.crawler_read_operation import bind_read_operation
    with bind_read_operation(operation_token='op', account_id='a', phase='creator',
                             attempt_id='attempt', payload_hash='hash'):
        with pytest.raises(ValueError, match='cannot deliver'):
            MediaCrawlerAdapter().run_creator('dy', 'creator', 10, 0, 1, 5, False, tmp_path,
                **(dict(collect_comments=False, collect_media=False) | options))


def test_analyzed_content_keys_only_returns_completed(tmp_path: Path):
    store = IngestionStore(tmp_path / "a.sqlite3")
    batch = tmp_path / "b.json"
    batch.write_text(json.dumps({"task_id": "t", "platform": "dy", "keyword": "x",
                                 "items": [{"aweme_id": "p1"}, {"aweme_id": "p2"}], "comments": []}), encoding="utf-8")
    store.ingest_batch(batch, tmp_path / "raw")
    store.mark_content_status("dy", "p1", "completed", task_id="t")
    assert store.analyzed_content_keys("dy", ["p1", "p2", "p9"]) == {"p1"}


def test_run_detail_builds_single_id_command_and_tags_source_keyword(tmp_path: Path, monkeypatch):
    adapter = MediaCrawlerAdapter()
    captured = {}

    def fake_run_command(*, command, save_root, platform, max_notes, content_callback=None, **kwargs):
        captured["command"] = command
        contents = [{"aweme_id": "777", "desc": "x"}, {"aweme_id": "888", "desc": "other"}]
        if content_callback:
            content_callback(contents, [])
        return CrawlOutput(platform=platform, contents=contents, comments=[], output_dir=save_root)

    monkeypatch.setattr(adapter, "_run_command", fake_run_command)
    seen = []
    output = adapter.run_detail("dy", "777", source_keyword="上分", max_comments=300, max_concurrency=1,
                                max_items_per_minute=5, get_sub_comment=False, save_root=tmp_path,
                                content_callback=lambda contents, comments: seen.extend(contents))
    cmd = captured["command"]
    assert cmd[cmd.index("--type") + 1] == "detail"
    assert cmd[cmd.index("--specified_id") + 1] == "777"
    assert cmd[cmd.index("--max_comments_count_singlenotes") + 1] == "300"
    assert cmd[cmd.index("--get_media") + 1] == "true"
    assert [c["aweme_id"] for c in output.contents] == ["777"] and output.contents[0]["source_keyword"] == "上分"
    assert [c["aweme_id"] for c in seen] == ["777"] and seen[0]["source_keyword"] == "上分"


def _detail(adapter, root, **kwargs):
    return adapter.run_detail("dy", "777", source_keyword="上分", max_comments=300,
                              max_concurrency=1, max_items_per_minute=5,
                              get_sub_comment=False, save_root=root, **kwargs)


@pytest.mark.parametrize("count", [0, 2, 160, 300])
def test_detail_delivers_only_after_comments_complete(tmp_path, monkeypatch, count):
    adapter = MediaCrawlerAdapter()
    delivered, progress = [], []
    comments = [{"aweme_id": "777", "comment_id": str(i), "content": "评论"} for i in range(count)]

    def collect(**kwargs):
        # Model real detail mode: post exists while comments are still pending.
        assert kwargs["content_callback"] is None
        assert kwargs["progress_callback"] is None
        assert kwargs["save_root"] != tmp_path
        assert not delivered and not progress
        # Include duplicate/foreign rows as shared-output defense.
        return CrawlOutput("dy", [{"aweme_id": "777"}, {"aweme_id": "777", "desc": "final"}],
                           comments + comments[:1] + [{"aweme_id": "888", "comment_id": "foreign"}], kwargs["save_root"])

    monkeypatch.setattr(adapter, "_run_command", collect)
    result = _detail(adapter, tmp_path, stream_items=True,
                     content_callback=lambda c, m: delivered.append((c, m)),
                     progress_callback=lambda *x: progress.append(x))
    assert len(delivered) == 1
    assert delivered[0] == (result.contents, comments)
    assert progress == [(1, 1)]
    assert result.contents[0]["desc"] == "final"
    # Reopening after restart must preserve the same complete payload.
    for reader in (adapter.load_latest_output, adapter._load_platform_output):
        reopened = reader(tmp_path, "dy")
        assert reopened.contents == result.contents
        assert reopened.comments == comments


@pytest.mark.parametrize("failure", ["error", "media", "empty", "stopped"])
def test_detail_partial_attempt_never_reaches_ingestion(tmp_path, monkeypatch, failure):
    adapter = MediaCrawlerAdapter()
    delivered = []
    stop = {"value": False}

    def collect(**kwargs):
        directory = kwargs["save_root"] / "douyin" / "jsonl"
        directory.mkdir(parents=True)
        (directory / "detail_contents_partial.jsonl").write_text('{"aweme_id":"777"}\n')
        assert kwargs["content_callback"] is None
        if failure == "error":
            raise CrawlerCollectionIncompleteError("comment fetch failed")
        if failure == "media":
            raise CrawlerMediaDownloadError("media_download_failed")
        if failure == "stopped":
            stop["value"] = True
            assert kwargs["stop_checker"]()
            stop["value"] = False  # Stop must remain latched even if control changes.
        return CrawlOutput("dy", [] if failure == "empty" else [{"aweme_id": "777"}], [], kwargs["save_root"])

    monkeypatch.setattr(adapter, "_run_command", collect)
    kwargs = dict(content_callback=lambda *x: delivered.append(x), stop_checker=lambda: stop["value"])
    if failure == "stopped":
        assert _detail(adapter, tmp_path, **kwargs).contents == []
    else:
        with pytest.raises(CrawlerCollectionIncompleteError):
            _detail(adapter, tmp_path, **kwargs)
    assert delivered == []
    assert adapter._load_platform_output(tmp_path, "dy").contents == []
    assert list((tmp_path / "detail_attempts").rglob("*.jsonl"))  # diagnostics retained


def test_detail_retry_uses_fresh_attempt_and_replaces_old_comments(tmp_path, monkeypatch):
    adapter = MediaCrawlerAdapter()
    attempts = []

    def collect(**kwargs):
        root = kwargs["save_root"]
        assert not (root / "douyin").exists()
        attempts.append(root)
        media = root / "douyin" / "images" / "777"
        media.mkdir(parents=True)
        (media / "image.jpg").write_bytes(b"image")
        return CrawlOutput("dy", [{"aweme_id": "777"}],
                           [{"aweme_id": "777", "comment_id": str(len(attempts))}], root)

    monkeypatch.setattr(adapter, "_run_command", collect)
    _detail(adapter, tmp_path)
    result = _detail(adapter, tmp_path)
    assert attempts[0] != attempts[1]
    assert adapter._load_platform_output(tmp_path, "dy").comments == result.comments
    assert (tmp_path / "douyin" / "images" / "777" / "image.jpg").read_bytes() == b"image"


def test_complete_snapshot_survives_delivery_failure(tmp_path, monkeypatch):
    adapter = MediaCrawlerAdapter()
    monkeypatch.setattr(adapter, "_run_command", lambda **kw: CrawlOutput(
        "dy", [{"aweme_id": "777"}], [{"aweme_id": "777", "comment_id": "c"}], kw["save_root"]))

    def fail_delivery(*args):
        raise RuntimeError("ingestion unavailable")

    with pytest.raises(CrawlerCollectionIncompleteError, match="交付入库失败"):
        _detail(adapter, tmp_path, content_callback=fail_delivery)
    assert adapter._load_platform_output(tmp_path, "dy").comments == [{"aweme_id": "777", "comment_id": "c"}]


def test_detail_status_observes_only_current_target_and_throttles(tmp_path, monkeypatch):
    from backend.audit_agent import crawler_adapter as module
    adapter = MediaCrawlerAdapter()
    clock = [100.0]
    monkeypatch.setattr(module, 'monotonic', lambda: clock[0])
    messages = []
    delivered = []

    def collect(**kw):
        kw['started_callback']()
        root = kw['save_root'] / 'douyin'
        data = root / 'jsonl'
        data.mkdir(parents=True)
        (data / 'detail_contents_now.jsonl').write_text('{"aweme_id":"777"}\n{"aweme_id":"888"}\n')
        comments = data / 'detail_comments_now.jsonl'
        comments.write_text('{"aweme_id":"777","comment_id":"c1"}\n' * 2
                            + '{"aweme_id":"888","comment_id":"foreign"}\n{"partial":')
        status = root / 'collection_status'
        status.mkdir()
        (status / 'media-broken.json').write_text('{')
        (status / 'media-now.json').write_text(json.dumps(dict(platform='dy', content_id='777', stage='media', status='complete')))
        observe = kw['diagnostic_callback']
        observe(False)
        assert not delivered
        assert sum('已取得目标' in x for x in messages) == 1
        assert sum('媒体采集完成' in x for x in messages) == 1
        assert '评论 1 条' in messages[-1]
        comments.write_text('{"aweme_id":"777","comment_id":"c1"}\n{"aweme_id":"777","comment_id":"c2"}\n')
        clock[0] += 6
        observe(False)
        assert '评论 1 条' in messages[-1]
        clock[0] += 10
        observe(False)
        assert '评论 2 条' in messages[-1]
        with comments.open('a') as f:
            f.write('{"aweme_id":"777","comment_id":"c3"}\n')
        observe(True)
        assert '评论 3 条' in messages[-1]
        return adapter._load_platform_output(kw['save_root'], 'dy')

    monkeypatch.setattr(adapter, '_run_command', collect)
    result = _detail(adapter, tmp_path, status_callback=messages.append,
                     content_callback=lambda *args: delivered.append(args))
    assert messages[0] == '采集进程已启动，正在读取目标作品'
    assert len(messages) == 6
    assert len(result.comments) == 3 and len(delivered) == 1
    assert not any('审核完成' in x for x in messages)


def test_detail_status_failure_and_retries_do_not_change_collection(tmp_path, monkeypatch):
    adapter = MediaCrawlerAdapter()
    roots = []
    callbacks = []

    def collect(**kw):
        roots.append(kw['save_root'])
        kw['started_callback']()
        data = kw['save_root'] / 'douyin' / 'jsonl'
        data.mkdir(parents=True)
        (data / 'detail_contents_now.jsonl').write_text('{"aweme_id":"777"}\n')
        kw['diagnostic_callback'](True)
        if len(roots) == 1:
            raise CrawlerCollectionIncompleteError('fixture failure')
        return adapter._load_platform_output(kw['save_root'], 'dy')

    def broken_observer(message):
        callbacks.append(message)
        raise RuntimeError('logging unavailable')

    monkeypatch.setattr(adapter, '_run_command', collect)
    with pytest.raises(CrawlerCollectionIncompleteError, match='fixture failure'):
        _detail(adapter, tmp_path, status_callback=broken_observer)
    assert _detail(adapter, tmp_path, status_callback=broken_observer).contents
    assert roots[0] != roots[1]
    assert sum('已取得目标' in x for x in callbacks) == 2


def test_detail_without_status_observer_keeps_command_contract(tmp_path, monkeypatch):
    adapter = MediaCrawlerAdapter()

    def collect(**kw):
        assert 'diagnostic_callback' not in kw
        assert kw['started_callback'] is None
        return CrawlOutput('dy', [{'aweme_id': '777'}], [], kw['save_root'])

    monkeypatch.setattr(adapter, '_run_command', collect)
    assert _detail(adapter, tmp_path).contents


@pytest.mark.parametrize('collect_comments,collect_media', [(False, False), (True, True)])
def test_detail_status_ignores_disabled_scope_and_foreign_media(tmp_path, monkeypatch, collect_comments, collect_media):
    adapter = MediaCrawlerAdapter()
    messages = []

    def collect(**kw):
        root = kw['save_root'] / 'douyin'
        data = root / 'jsonl'
        data.mkdir(parents=True)
        (data / 'detail_contents_now.jsonl').write_text('{"aweme_id":"777"}\n')
        (data / 'detail_comments_now.jsonl').write_text('{"aweme_id":"888","comment_id":"foreign"}\n')
        status = root / 'collection_status'
        status.mkdir()
        for name, record in [('foreign', dict(platform='dy', content_id='888', stage='media', status='complete')),
                             ('wrong-platform', dict(platform='xhs', content_id='777', stage='media', status='complete')),
                             ('wrong-stage', dict(platform='dy', content_id='777', stage='detail', status='complete')),
                             ('bad-shape', ['complete'])]:
            (status / f'media-{name}.json').write_text(json.dumps(record))
        kw['diagnostic_callback'](True)
        assert messages == ['已取得目标作品详情，正在完成本次采集']
        (status / 'media-own.json').write_text(json.dumps(dict(platform='dy', content_id='777', stage='media', status='failed')))
        kw['diagnostic_callback'](True)
        return adapter._load_platform_output(kw['save_root'], 'dy')

    monkeypatch.setattr(adapter, '_run_command', collect)
    _detail(adapter, tmp_path, status_callback=messages.append,
            collect_comments=collect_comments, collect_media=collect_media)
    assert len(messages) == (2 if collect_media else 1)
    assert not any('媒体采集完成' in x or '已采集评论' in x for x in messages)
