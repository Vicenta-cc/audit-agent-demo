"""Producer-only attachment preparation and immutable local consumer receipts."""
from __future__ import annotations
import fcntl
import hashlib
import json
import os
import re
import time
from pathlib import Path
from urllib.parse import urlsplit
from .geographic_media import _publish_record, _contained, _sha
from .scoped_selection import digest


def resources(comments, post_id):
    result=[]
    for index, comment in enumerate(comments):
        cid=str(comment.get('comment_id') or comment.get('id') or f'{post_id}:comment:{index+1}')
        source_text=str(comment.get('content') or comment.get('text') or '').strip()
        pictures=comment.get('pictures') or []
        if isinstance(pictures,str):
            try:
                pictures=json.loads(pictures)
            except ValueError:
                # Match the crawler/preview delimiter without cutting URL parameters.
                pictures=[p.strip() for p in re.split(r',\s*(?=https?://)', pictures, flags=re.I) if p.strip()]
        if not isinstance(pictures,list):
            pictures=[pictures]
        for number,picture in enumerate(pictures):
            url=picture if isinstance(picture,str) else (picture.get('url') or next(iter(picture.get('url_list') or []),'') if isinstance(picture,dict) else '')
            result.append(dict(comment_id=cid,source_text=source_text,resource_id=digest([cid,number,picture]),url=url))
    return result


def _reserve(root, config, size=0, resource=None, health=None, fence=lambda:None):
    root.mkdir(parents=True,exist_ok=True)
    with (root/'budget.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        path=root/'budget.json'
        state=json.loads(path.read_text()) if path.exists() else dict(attempts=0,bytes=0,resources=[])
        if resource and resource not in state['resources']:
            if len(state['resources']) >= config['task_max_resources']:
                return False
            state['resources'].append(resource)
        if not size and (state['attempts'] >= config['task_max_resources'] * config['download_attempts'] or state['bytes'] >= config['task_max_bytes']):
            return False
        state['attempts'] += int(not size)
        state['bytes'] += size
        from backend.investigation_creation.execution_health import commit_guard
        temporary=path.with_suffix('.pending')
        with commit_guard(health):
            fence()
            with temporary.open('w') as stream:
                json.dump(state,stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary,path)
        return state['bytes'] <= config['task_max_bytes']


def prepare(root, binding, comments, config, *, owner_id, download, fence, route_available, task_root=None, deferred_reason="resource_budget_or_route_unavailable", health=None):
    from backend.investigation_creation.execution_health import current_health, commit_guard
    health = health if health is not None else current_health()
    def publish(root, path, record, fence):
        with commit_guard(health):
            fence()
            return _publish_record(root, path, record, fence)
    root=Path(root).resolve()
    budget_root=Path(task_root).resolve() if task_root is not None else root
    entries=resources(comments,binding['content_key'])
    identity=dict(binding=binding,owner_id=owner_id,comments_digest=digest(comments),config=config)
    folder=root/'comment_media'/digest(identity)
    manifest=folder/'manifest.json'
    reference=root/'comment_media'/(digest(binding)+'.reference.json')
    if reference.exists() and json.loads(reference.read_text()) != identity:
        raise ValueError('comment source or frozen policy changed after delivery')
    if manifest.exists():
        publish(root,reference,identity,fence)
        return load(root,identity,fence=fence)
    results=[]
    for index,resource in enumerate(entries):
        fence()
        row=dict(resource,status='budget_deferred',sha256=None,path=None,attempts=[])
        if index >= config['post_max_resources'] or not route_available:
            row['error']='post_media_budget' if index >= config['post_max_resources'] else deferred_reason
            results.append(row)
            continue
        try:
            url = urlsplit(resource['url'])
            valid_url = url.scheme in {'http', 'https'} and bool(url.hostname) and not url.username and not url.password
            _ = url.port
        except (TypeError, ValueError):
            valid_url = False
        if not valid_url:
            row.update(status='failed', error='invalid_attachment_url')
            results.append(row)
            continue
        resource_folder=folder/resource['resource_id']
        start_path=resource_folder/'started.json'
        publish(root,start_path,dict(started=time.time()),fence)
        expires=json.loads(start_path.read_text())['started']+config['download_seconds']
        for attempt in range(config['download_attempts']):
            fence()
            if row['attempts']:
                retry_at=row['attempts'][-1].get('retry_at', 0)
                while time.time() < min(retry_at, expires):
                    fence()
                    time.sleep(min(0.05, max(0, min(retry_at, expires)-time.time())))
                fence()
            intent=resource_folder/f'{attempt}.intent.json'
            receipt=resource_folder/f'{attempt}.receipt.json'
            if receipt.exists():
                saved=json.loads(receipt.read_text())
                row['attempts'].append(saved)
                row['error']=saved.get('error', '')
                if saved['status']=='completed':
                    row.update(status='completed',path=saved['path'],sha256=saved['sha256'])
                    break
                if not saved.get('retryable'):
                    row['status']='failed'
                    break
                continue
            if intent.exists():
                row['attempts'].append(dict(status='result_unknown',attempt=attempt))
                row.update(status='budget_deferred',error='attempt_result_unknown_budget_consumed')
                break
            if time.time() >= expires:
                row.update(status='budget_deferred', error='download_deadline')
                break
            if not _reserve(budget_root/'comment_media_budget',config,resource=digest([binding,resource['resource_id']]),health=health,fence=fence):
                row.update(status='budget_deferred', error='task_media_budget')
                break
            publish(root,intent,dict(identity=identity,resource=resource,attempt=attempt),fence)
            target=resource_folder/f'{attempt}.source'
            consumed=0
            def count(size):
                nonlocal consumed
                consumed+=size
                if not _reserve(budget_root/'comment_media_budget',config,size,health=health,fence=fence):
                    from .asset_utils import _DownloadBudgetExceeded
                    raise _DownloadBudgetExceeded('task media byte budget exceeded')
            remaining=config['download_max_bytes']-sum(a.get('bytes',0) for a in row['attempts'])
            if remaining <= 0:
                row.update(status='budget_deferred', error='download_byte_budget')
                break
            response=download(resource['url'],target,max_bytes=remaining,
                              deadline=time.monotonic()+max(0,expires-time.time()),check_active=fence,on_bytes=count)
            saved=dict(attempt=attempt,status='failed',error=response.error,bytes=consumed,
                       retryable=response.status_code in {408,429,500,502,503,504} or response.error=='media request failed')
            if saved['retryable']:
                delay=getattr(response, 'retry_after_seconds', None)
                saved['retry_at']=time.time()+min(2.0, max(0.0, delay if delay is not None else 0.1))
            if response.path is not None:
                chosen=_contained(root,Path(response.path))
                if chosen != target:
                    raise ValueError('comment download target mismatch')
                saved.update(status='completed',path=str(chosen.relative_to(root)),sha256=_sha(chosen,fence),retryable=False)
            publish(root,receipt,saved,fence)
            row['attempts'].append(saved)
            row['status']=saved['status']
            row['error']=saved.get('error', '')
            if saved['status']=='completed':
                row.update(path=saved['path'],sha256=saved['sha256'])
                break
            if not saved['retryable']:
                break
        results.append(row)
    record=dict(version=1,identity=identity,resources=results)
    publish(root,manifest,record,fence)
    publish(root,root/'comment_media'/(digest(binding)+'.reference.json'),identity,fence)
    return load(root,identity,fence=fence)


def load(root,identity,*,fence):
    root=Path(root).resolve()
    record=json.loads(_contained(root,root/'comment_media'/digest(identity)/'manifest.json').read_text())
    if record['identity'] != identity:
        raise ValueError('comment media identity mismatch')
    for resource in record['resources']:
        fence()
        if resource['status']=='completed':
            path=_contained(root,root/resource['path'])
            if not path.is_file() or _sha(path,fence) != resource['sha256']:
                resource.update(status='failed',error='local_resource_changed')
            else:
                resource['local_path']=str(path)
    return record


def load_binding(root,binding,*,fence):
    root=Path(root).resolve()
    path=root/'comment_media'/(digest(binding)+'.reference.json')
    if not path.exists():
        return None
    identity=json.loads(_contained(root,path).read_text())
    if identity['binding'] != binding:
        raise ValueError('comment media binding mismatch')
    return load(root,identity,fence=fence)


def ordinary_binding(job_id,platform,item):
    from .ingestion import content_identity
    return dict(job_id=job_id,platform=platform,content_key=content_identity(item,platform),
                content_digest=digest(item),kind='ordinary_comment_media')


def complete_manifest_scope(manifest, comments, post_id):
    """Represent missing local receipts as gaps in an explicitly enabled scope.

    This is a consumer projection, never a producer receipt or download request.
    Frozen historical tasks without media enabled do not call this function.
    """
    expected = resources(comments, post_id)
    if not expected:
        return manifest
    saved = {row['resource_id']: row for row in (manifest or {}).get('resources', [])}
    return {**(manifest or {'identity': {'missing_manifest_for': post_id}}),
            'resources': [saved.get(row['resource_id']) or {
                **row, 'status': 'failed', 'error': 'attachment_receipt_missing' if manifest else 'comment_media_not_prepared'
            } for row in expected]}
