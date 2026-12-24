"""Offline external producer; real inherited Route/authority/result protocols.

Run only as the subprocess of test_startup_continuity_protocol. No browser or
network is opened. Synthetic rows replace platform responses, not authorization.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import socket
import time


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--save_data_path', required=True)
    parser.add_argument('--phase', required=True)
    parser.add_argument('--comment-fixtures', action='store_true')
    parser.add_argument('--fixture-assets', default='')
    parser.add_argument('--auth-rejected', action='store_true')
    parser.add_argument('--keyword', default='')
    parser.add_argument('--content-id', default='')
    parser.add_argument('--delay-ack', type=float, default=0)
    parser.add_argument('--omit-result', action='store_true')
    parser.add_argument('--geographic-options', default='')
    args, _ = parser.parse_known_args()
    if args.comment_fixtures:
        import faulthandler
        import signal
        faulthandler.enable()
        faulthandler.register(signal.SIGUSR1, all_threads=True)
        faulthandler.dump_traceback_later(80)
    def forbidden(*a, **kw):
        raise AssertionError('offline child attempted network')
    socket.socket.connect = forbidden
    from tools import read_result
    from tools.collection_route import load_route_from_env
    from tools.bound_proxy import obtain_route_ack
    from tools.request_authority import AuthorityClient
    read_result.initialize()
    error = None
    client = None
    tokens = None
    cleanup = True
    continuation = None
    try:
        snap = load_route_from_env(account_id=os.environ['MEDIACRAWLER_ACCOUNT_ID'])
        client = AuthorityClient(snap)
        time.sleep(args.delay_ack)
        obtain_route_ack(snap)
        client.call('initialize')
        client.call('authorize_pinned_context')
        read_result.set_phase(args.phase)
        if args.geographic_options:
            from tools.geographic_continuation_v3 import ContinuationStore
            continuation = ContinuationStore(json.loads(args.geographic_options))
            continuation.begin(dict(account_id=snap.account_id, keyword=args.keyword,
                start_page=1, search_page_limit=10), 10)
            continuation.start_page(10)
        while True:
            grant = client.call('reserve', {'operation': args.phase, 'lease_seconds': 60})
            if grant['delay'] == 0:
                break
            time.sleep(grant['delay'])
        tokens = grant['scope_tokens']
        client.call('consume', {'grant': grant['grant']})
        print('OFFLINE_REQUEST_CONSUMED ' + json.dumps({
            'phase': args.phase, 'identity': json.loads(os.environ[read_result.IDENTITY_ENV]),
            'route': snap.operation_id, 'pid': os.getpid()}), flush=True)
        if args.auth_rejected:
            raise read_result.AuthenticationRejected()
        provenance = dict(schema_version=1, observation_id='offline-' + snap.operation_id,
            source_task_id=os.environ['MEDIACRAWLER_SOURCE_TASK_ID'],
            source_batch_id=os.environ['MEDIACRAWLER_SOURCE_BATCH_ID'], collected_at=time.time(),
            platform='dy', source_account_id=snap.account_id, route_mode=snap.route_mode,
            proxy_id=snap.proxy_id, binding_revision=snap.binding_revision,
            config_revision=snap.config_revision, observed_exit_ip=snap.observed_exit_ip,
            observed_exit_at=snap.observed_exit_at, exit_generation=snap.exit_generation,
            snapshot_digest=snap.snapshot_digest, operation_id=snap.operation_id,
            lease_id=snap.lease_id, lease_version=snap.lease_version, context_id=snap.context_id)
        word_key = hashlib.sha256(args.keyword.encode()).hexdigest()[:12] if args.geographic_options else args.keyword
        keys = [args.content_id] if args.content_id else [f'{snap.account_id}-{word_key}-{i}' for i in range(10)]
        rows = [dict(aweme_id=key, title='独山子欠薪离线事件记录', desc='精采原文',
            user_id='offline-author', sec_uid='offline-sec-user', nickname='离线作者',
            follower_count=1, source_keyword=args.keyword, collection_route_provenance=provenance)
            for key in keys]
        if args.fixture_assets and args.phase == 'detail':
            import shutil
            assets = Path(args.fixture_assets)
            kind = 'videos' if args.keyword == '离线第二词' else 'images'
            filename = 'video.mp4' if kind == 'videos' else '000.png'
            source = assets / ('video.mp4' if kind == 'videos' else 'image.png')
            destination = Path(args.save_data_path) / 'douyin' / kind / args.content_id / filename
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
            rows[0].update(aweme_type='0' if kind == 'videos' else '68',
                video_download_url='https://example.test/video.mp4' if kind == 'videos' else '',
                note_download_url='https://example.test/image.png' if kind == 'images' else '')
            status = Path(args.save_data_path) / 'douyin' / 'collection_status'
            status.mkdir(parents=True, exist_ok=True)
            (status / ('media-' + hashlib.sha256(args.content_id.encode()).hexdigest() + '.json')).write_text(
                json.dumps(dict(platform='dy', content_id=args.content_id, stage='media', status='complete')))
        output = Path(args.save_data_path) / 'douyin' / 'jsonl'
        output.mkdir(parents=True, exist_ok=True)
        (output / 'offline_contents_1.jsonl').write_text(
            ''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in rows))
        if args.comment_fixtures:
            print('OFFLINE_ROWS ' + json.dumps(dict(phase=args.phase, count=len(rows),
                attempt=json.loads(os.environ[read_result.IDENTITY_ENV])['attempt_id'])), flush=True)
        if args.fixture_assets and args.phase == 'detail':
            comments = [dict(aweme_id=args.content_id, comment_id=args.content_id + '-' + cid,
                content=body, pictures=['https://example.test/' + name] if name else [])
                for cid, body, name in [('text', '完整评论文字', ''), ('image', '图片文字', 'image.png'),
                    ('gif', '动画文字', 'animation.gif')]]
            (output / 'offline_comments_1.jsonl').write_text(
                ''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in comments))
        if args.comment_fixtures and args.phase == 'detail'  and args.keyword == '离线第二词':
            comments = [dict(aweme_id=args.content_id, comment_id=args.content_id + '-' + cid,
                content=body, pictures=['https://example.test/' + name])
                for cid, body, name in [('image', '图片文字', 'image.png'),
                    ('gif', '动画文字', 'animation.gif'),
                    ('failed', '附件失败仍保留文本', 'unavailable.png')]]
            (output / 'offline_comments_1.jsonl').write_text(
                ''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in comments))
        if continuation:
            continuation.save_page({'items': rows})
            for ordinal, row in enumerate(rows):
                continuation.start_item(row['aweme_id'], row, ordinal)
                continuation.complete_item(row['aweme_id'], row)
            continuation.advance(next_page=True, search_id='offline', exhausted=True)
            continuation.complete_batch()
            continuation.finish_success()
            status = output.parent / 'collection_status'
            status.mkdir()
            (status / 'offline_geographic_summary.json').write_text(json.dumps(continuation.summary()))
    except BaseException as exc:
        error = exc
        print('OFFLINE_CHILD_FAILURE ' + type(exc).__name__ + ' ' + str(exc), flush=True)
    finally:
        if client is not None:
            try:
                if tokens:
                    client.call('release', {'scope_tokens': tokens})
            except BaseException:
                cleanup = False
            client.close()
        if continuation is not None:
            continuation.close()
        if not args.omit_result:
            read_result.publish(error, cleanup_complete=cleanup)
    return int(error is not None)


if __name__ == '__main__':
    raise SystemExit(main())
