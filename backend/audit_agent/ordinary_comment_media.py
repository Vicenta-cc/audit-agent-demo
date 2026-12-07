"""Current-child evidence for the ordinary producer's comment-media handoff."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .geographic_media import MediaReadiness, _sha


class OrdinaryMediaItem(dict):
    """Parent-only evidence; never included in content JSON or source digests."""

    def __init__(self, item=(), evidence=None):
        super().__init__(item)
        # dataclasses.asdict reconstructs dict subclasses from their entries.
        # Such copies carry no parent-only readiness evidence.
        self.media_handoff = evidence


def handoff_evidence(spool, content_id, *, final):
    receipt = f"douyin/collection_status/{spool.run_id}_media-{hashlib.sha256(content_id.encode()).hexdigest()}.json"
    prefixes = (f"douyin/images/{content_id}/", f"douyin/videos/{content_id}/")
    hashes = {}
    # _source_versions contains only files successfully synchronized by this
    # child, including identical files already present in the destination.
    for parts in spool._source_versions:
        key = "/".join(spool._target_parts(parts))
        if key != receipt and not key.startswith(prefixes):
            continue
        try:
            hashes[key] = spool._published.get(key) or _sha(spool.destination / key, lambda: None)
        except (OSError, ValueError):
            continue
    return dict(root=str(spool.destination.resolve()), run_id=spool.run_id,
                receipt=receipt, hashes=hashes, final=final)


def required_media_state(root, item, policy):
    """Return ready, pending, or missing; never authorize a download here."""
    evidence = getattr(item, 'media_handoff', None)
    required = MediaReadiness.required(**policy)
    if not required:
        return 'ready'
    if not evidence:
        return 'missing'
    task_root = Path(root).resolve()
    root = Path(evidence["root"]).resolve()
    if not root.is_relative_to(task_root):
        return "missing"
    content_id = str(item.get('aweme_id') or '')
    receipt = f"douyin/collection_status/{evidence['run_id']}_media-{hashlib.sha256(content_id.encode()).hexdigest()}.json"
    pending = 'missing' if evidence['final'] else 'pending'

    def verified(relative):
        path = root / relative
        if not path.resolve().is_relative_to(root) or path.is_symlink():
            return False
        expected = evidence['hashes'].get(relative)
        return bool(expected and path.stat().st_size and _sha(path, lambda: None) == expected)

    try:
        if evidence['receipt'] != receipt or not verified(receipt):
            return pending
        status = json.loads((root / receipt).read_text())
        if (status.get('platform'), status.get('content_id'), status.get('stage')) != ('dy', content_id, 'media'):
            return pending
        if status.get('status') in {'failed', 'interrupted'}:
            return 'missing'
        if status.get('status') != 'complete':
            return pending
        for kind, index, _ in required:
            filename = 'video.mp4' if kind == 'videos' else f'{index:03d}.jpeg'
            if not verified(f'douyin/{kind}/{content_id}/{filename}'):
                return pending
    except (OSError, ValueError, KeyError, TypeError):
        return pending
    return 'ready'
