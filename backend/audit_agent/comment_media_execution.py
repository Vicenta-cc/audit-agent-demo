"""Original-task comment receipts; local-only consumer of prepared manifests."""
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
import time
import errno
import sys

from .analysis_errors import audit_storage_write

from backend.domain.comment_audit import merge_comment_media
from backend.investigation_creation.execution_health import commit_guard
from .comment_media import REVISION, DecodeBudget, prepare_comment_media
from .comment_media_audit import audit_comment_media


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def _save(path, value, check_active, health):
    pending = None
    try:
        with audit_storage_write():
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as stream:
                pending = Path(stream.name)
                os.chmod(pending, 0o600)
                json.dump(value, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
        check_active()
        with audit_storage_write(), commit_guard(health):
            check_active()
            os.replace(pending, path)
    finally:
        primary_error = sys.exc_info()[1]
        if pending is not None:
            try:
                with audit_storage_write():
                    pending.unlink(missing_ok=True)
            except Exception:
                if primary_error is None:
                    raise


def text_receipt_path(root, subject, comment, media_summary, profile, inference_options=None):
    # Depend only on text inputs/template, not the new media policy revision.
    binding = dict(platform=subject.platform, post=subject.note_id, comment=comment['comment_id'],
        text=comment.get('source_text', ''), translation=comment.get('translation_zh', ''),
        title=subject.title, desc=subject.desc, title_zh=subject.title_zh, desc_zh=subject.desc_zh,
        media_summary=media_summary, template=profile.get('comment_prompt_template'),
        inference=inference_options or profile.get('inference_settings', {}).get('comment_audit'), rules=profile.get('stage_rule_ids', {}).get('comment_audit'))
    return Path(root) / 'comment_media_receipts' / ('text-' + _digest(binding) + '.json')


def read_text_receipt(path):
    if not path.exists():
        return None
    try:
        receipt = json.loads(path.read_text())
    except (ValueError, OSError):
        return None
    result = receipt.get('result')
    return result if isinstance(result, dict) and result.get('audit_status') == 'completed' else None


def save_text_receipt(path, result, check_active, health):
    _save(path, {'result': result}, check_active, health)


def execute_comment_media(comment, text_audit, *, subject, root, profile,
                          media_summary, check_active, health=None, on_progress=None):
    if subject.platform != 'dy':
        return {**comment, **text_audit}
    config = profile['comment_media_config']
    manifest = subject.comment_media_manifest
    resources = [r for r in manifest.get('resources', []) if r.get('comment_id') == comment['comment_id']]
    if not resources:
        return {**comment, **text_audit}
    receipts = []
    def progress(event, resource, **details):
        if on_progress is not None:
            check_active()
            on_progress(event, resource, details)

    def record(result):
        receipts.append(result)
        progress("finished", resource, result=result, elapsed=time.monotonic() - started)

    for resource in resources:
        check_active()
        resource_id = resource['resource_id']
        started = time.monotonic()
        progress("started", resource)
        if resource.get('source_text') != str(comment.get('source_text') or comment.get('content') or '').strip():
            record(dict(resource_id=resource_id, audit_status='failed', reason='comment_source_changed'))
            continue
        if resource.get('status') != 'completed':
            record(dict(resource_id=resource_id, audit_status='failed',
                                 reason=resource.get('reason') or resource.get('error') or resource.get('status') or 'download_failed'))
            continue
        revision = config.get('decode_revision', REVISION)
        # The preceding policy uses the same receipt contract. Keep read-only
        # reuse while tasks frozen under it remain resumable; do not run its
        # unfinished resources through the newer decoder.
        if revision not in {REVISION, 'comment-visual-time-nine-v1'}:
            record(dict(resource_id=resource_id, audit_status='failed', reason='decode_revision_mismatch'))
            continue
        binding = dict(manifest=manifest['identity'], resource=resource_id, source_hash=resource.get('sha256'),
            comment=comment['comment_id'], text=comment.get('source_text'), translation=text_audit.get('translation_zh'),
            title=subject.title, desc=subject.desc, media_summary=media_summary, config=config)
        path = Path(root) / 'comment_media_receipts' / (_digest(binding) + '.json')
        saved = {}
        if path.exists():
            try:
                saved = json.loads(path.read_text())
            except (ValueError, OSError):
                record(dict(resource_id=resource_id, audit_status='failed', reason='untrusted_receipt'))
                continue
        # Recheck local source before trusting any saved success.
        source = Path(resource['local_path'])
        maximum = config['decode_budget']['max_bytes']
        try:
            with source.open('rb') as stream:
                data = stream.read(maximum + 1)
            if len(data) > maximum or sha256(data).hexdigest() != resource['sha256']:
                raise ValueError('source_hash_mismatch')
        except (OSError, ValueError) as exc:
            record(dict(resource_id=resource_id, audit_status='failed', reason=str(exc)[:180]))
            continue
        if isinstance(saved.get('result'), dict):
            record(saved['result'])
            continue
        if revision != REVISION:
            record(dict(resource_id=resource_id, audit_status='failed', reason='decode_revision_mismatch'))
            continue
        attempts = int(saved.get('attempts_used', 0))
        if attempts >= config['max_requests']:
            record(saved.get('result') or dict(resource_id=resource_id, audit_status='failed', reason='request_budget'))
            continue
        try:
            prepared = prepare_comment_media(source, Path(root) / 'comment_media_prepared' / _digest(binding),
                budget=DecodeBudget(**config['decode_budget']), check_active=check_active,
                expected_hash=resource['sha256'])
        except (ValueError, OSError) as exc:
            if isinstance(exc, InterruptedError):
                raise
            if isinstance(exc, OSError) and exc.errno in {errno.ENOSPC, errno.ENOMEM, errno.EIO}:
                raise
            result = dict(resource_id=resource_id, audit_status='failed', reason='decode_failed:' + str(exc)[:160])
            _save(path, {'attempts_used': attempts, 'result': result}, check_active, health)
            record(result)
            continue
        started_at = saved.get('started_at', time.time())
        remaining = config['max_seconds'] - max(0, time.time() - started_at)
        if remaining <= 0:
            record(dict(resource_id=resource_id, audit_status='failed', reason='deadline'))
            continue
        def before_request(number):
            _save(path, {'attempts_used': number, 'started_at': started_at,
                         'binding_hash': _digest(binding)}, check_active, health)
            progress("request", resource, attempt=number, maximum=config['max_requests'])
        context = json.dumps(dict(text=comment.get('source_text', ''), translation=text_audit.get('translation_zh', ''),
            title=subject.title, desc=subject.desc, media_summary=media_summary), ensure_ascii=False)
        result = audit_comment_media(prepared, comment_id=comment['comment_id'], resource_id=resource_id,
            context=context, frozen_config={**config, 'max_seconds': remaining}, attempts_used=attempts,
            before_request=before_request, check_active=check_active)
        result.update(kind=prepared['kind'], frames=prepared['frames'], coverage=prepared['coverage'],
                      revision=prepared['revision'], source_frame_count=prepared['source_frame_count'],
                      time_basis=prepared['time_basis'],
                      source_hash=resource['sha256'], asset_rel=str(Path(prepared['path']).relative_to(root)))
        for field in ('input_hash', 'source_format', 'source_image_count', 'primary_image_index'):
            if field in prepared:
                result[field] = prepared[field]
        _save(path, {'attempts_used': result['attempts_used'], 'started_at': started_at, 'result': result}, check_active, health)
        record(result)
    merged = merge_comment_media(comment, text_audit, receipts, rule_ids=config['rule_ids'])
    merged['audit_scope'] = dict(strategy='visual_only', rules_revision=_digest([config['rule_ids'], config.get('prompt')]),
        policy_revision=_digest(config), source_revision=_digest([subject.platform, subject.note_id, comment['comment_id'],
            comment.get('source_text') or comment.get('content'), subject.title, subject.desc]),
        attachment_revision=_digest([r.get('sha256') for r in resources]),
        attachments_verified=all(bool(r.get('sha256')) for r in resources))
    return merged
