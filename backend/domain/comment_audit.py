"""Pure comment-media response validation; no transport or completion statistics.

Callers supply identities and allowlists from the frozen task, never from the
model. A validated response is not proof of visual accuracy or durable ownership.
"""
from collections.abc import Mapping
from hashlib import sha256
import json

CONTRACT_VERSION = "comment-media-v1"


def _text(value, name, limit):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"Invalid {name}")
    return value


def validate_media_response(response, *, comment_id, resource_id, frame_ids,
                            rule_ids, rule_aliases=None):
    """Validate one static image or sampled animation against frozen allowlists.

    Static input has an empty frame allowlist; animation findings must cite at
    least one allowed frame. Unknown/unreadable results remain failed, not safe.
    """
    _text(comment_id, "comment_id", 1024)
    _text(resource_id, "resource_id", 1024)
    rules = set(rule_ids)
    frames = set(frame_ids)
    if not rules or any(not isinstance(x, str) or not x for x in rules | frames):
        raise ValueError("Invalid frozen allowlist")
    aliases = dict(rule_aliases or {})
    if any(v not in rules or (k in rules and k != v) for k, v in aliases.items()):
        raise ValueError("Invalid frozen rule alias")
    if not isinstance(response, Mapping) or set(response) != {
        "resource_id", "judgeable", "reason", "findings"
    }:
        raise ValueError("Invalid media response fields")
    if response["resource_id"] != resource_id or type(response["judgeable"]) is not bool:
        raise ValueError("Invalid resource or judgeability")
    reason = _text(response["reason"], "reason", 500)
    items = response["findings"]
    if not isinstance(items, list) or len(items) > 32:
        raise ValueError("Invalid findings")
    findings, seen = [], set()
    for item in items:
        if not isinstance(item, Mapping) or set(item) != {
            "rule_id", "risk_level", "reason", "visual_quote", "frame_ids", "judgeable"
        }:
            raise ValueError("Invalid finding fields")
        # A finding is a confirmed judgment, even if another required part of
        # the resource is unreadable. Uncertain guesses cannot become findings.
        if item["judgeable"] is not True:
            raise ValueError("Finding must be independently judgeable")
        rule = _text(item["rule_id"], "rule_id", 256)
        rule = aliases.get(rule, rule)
        if rule not in rules or item["risk_level"] not in ("low", "medium", "high"):
            raise ValueError("Unknown rule or risk level")
        refs = item["frame_ids"]
        if not isinstance(refs, list) or any(not isinstance(x, str) for x in refs):
            raise ValueError("Invalid frame references")
        if len(refs) != len(set(refs)) or not set(refs) <= frames or (frames and not refs):
            raise ValueError("Unknown, duplicate or missing frame references")
        basis = _text(item["reason"], "finding reason", 500)
        quote = item["visual_quote"]
        if not isinstance(quote, str) or len(quote) > 300:
            raise ValueError("Invalid visual quote")
        identity = [comment_id, resource_id, rule, sorted(refs)]
        digest = sha256(json.dumps(identity, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
        if digest in seen:
            raise ValueError("Duplicate finding")
        seen.add(digest)
        findings.append(dict(evidence_id=f"comment:{comment_id}/finding:{digest}",
                             comment_id=comment_id, resource_id=resource_id,
                             audit_status="completed",
                             rule_id=rule, frame_ids=sorted(refs), risk_level=item["risk_level"],
                             reason=basis, visual_quote=quote))
    return dict(contract_version=CONTRACT_VERSION, resource_id=resource_id,
                audit_status="completed" if response["judgeable"] else "failed",
                reason=reason, findings=findings)


def confirmed_media_findings(comment, *, resources, rule_ids, rule_aliases=None):
    """Read confirmed subfindings, independent of parent/resource completion.

    resources maps server-owned resource IDs to allowed frame IDs. Receipts must
    retain the original response; a legacy failed/high scalar never qualifies.
    Only use this at the initial validation boundary: persisted immutable
    findings must not be replaced by revalidating a mutable provider response.
    This is not a receipt authentication or execution-token validation function.
    """
    result = []
    for receipt in comment.get("media_audits", []):
        if not isinstance(receipt, Mapping) or receipt.get("audit_status") not in {"completed", "failed"}:
            continue
        resource = receipt.get("resource_id")
        if not isinstance(resource, str) or resource not in resources:
            continue
        try:
            validated = validate_media_response(
                receipt.get("response"), comment_id=comment["comment_id"],
                resource_id=resource, frame_ids=resources[resource],
                rule_ids=rule_ids, rule_aliases=rule_aliases)
        except (ValueError, KeyError):
            continue
        result.extend(validated["findings"])
    return list({f["evidence_id"]: f for f in result}.values())


def confirmed_comment_findings(comment):
    """Read program-validated frozen child judgments, never legacy failed/high."""
    if comment.get('media_contract_version') != CONTRACT_VERSION:
        return []
    identifier = str(comment.get('comment_id') or '')
    return [dict(f) for f in comment.get('findings', [])
            if isinstance(f, Mapping) and f.get('audit_status') == 'completed'
            and f.get('comment_id') == identifier and f.get('rule_id')
            and str(f.get('evidence_id', '')).startswith(f'comment:{identifier}/finding:')
            and f.get('risk_level') in {'low', 'medium', 'high'}]


def merge_comment_media(comment, text_audit, media_audits, *, rule_ids):
    """Combine validated receipts without changing text judgments or parent counts."""
    if not media_audits:
        return {**comment, **text_audit}
    rules = set(rule_ids)
    identifier = str(comment['comment_id'])
    findings = []
    text_required = bool(str(comment.get('source_text') or comment.get('content') or '').strip())
    if text_required and text_audit.get('audit_status') == 'completed' and text_audit.get('rule_id') in rules and text_audit.get('risk_level') in {'low', 'medium', 'high'}:
        identity = sha256(json.dumps([identifier, 'text', text_audit['rule_id']]).encode()).hexdigest()
        findings.append({**text_audit, 'comment_id': identifier,
                         'evidence_id': f'comment:{identifier}/finding:{identity}',
                         'evidence_kind': 'text', 'reason': text_audit.get('risk_basis', ''),
                         'text': comment.get('source_text') or comment.get('content', '')})
    for media in media_audits:
        if media.get('contract_version') != CONTRACT_VERSION:
            continue
        for finding in media.get('findings', []):
            if (finding.get('audit_status') == 'completed' and finding.get('comment_id') == identifier
                    and finding.get('resource_id') == media.get('resource_id')
                    and finding.get('rule_id') in rules and finding.get('risk_level') in {'low','medium','high'}):
                findings.append({**finding, 'evidence_kind': 'media'})
    for finding in findings:
        finding.setdefault('risk_score', {'low':30, 'medium':60, 'high':90}[finding['risk_level']])
        finding.setdefault('exemption_basis', '')
        finding.setdefault('resource_id', '')
        finding.setdefault('frame_ids', [])
        finding.setdefault('visual_quote', '')
        finding.setdefault('text', finding.get('visual_quote') or finding.get('reason', ''))
    complete = (not text_required or text_audit.get('audit_status') == 'completed') and all(m.get('contract_version') == CONTRACT_VERSION and m.get('audit_status') == 'completed' for m in media_audits)
    rank = {'none': 0, 'low': 30, 'medium': 60, 'high': 90}
    strongest = max(findings, key=lambda f: rank[f['risk_level']], default={})
    level = strongest.get('risk_level', 'none' if complete else 'unavailable')
    sampled = sum(m.get('coverage') == 'sampled' for m in media_audits)
    primary_images = sum(m.get('coverage') == 'primary_image' and m.get('source_format') == 'HEIC'
                         for m in media_audits)
    coverage_notes = []
    if sampled:
        coverage_notes.append('GIF按最多9帧抽样')
    if primary_images:
        coverage_notes.append('HEIC仅审核静态主图，不覆盖其他画面')
    coverage_notes.append('仅代表审核范围内判断')
    return {**comment, **text_audit, 'media_contract_version': CONTRACT_VERSION,
            'text_audit': dict(text_audit), 'media_audits': media_audits, 'findings': findings,
            'audit_source': 'comment_media', 'audit_status': 'completed' if complete else 'failed',
            'risk_level': level, 'risk_score': rank.get(level),
            'rule_id': strongest.get('rule_id', ''), 'risk_basis': strongest.get('reason', ''),
            'exemption_basis': strongest.get('exemption_basis', ''),
            'coverage_summary': {'sampled_media': sampled,
                'heic_primary_images': primary_images,
                'failed_media': sum(m.get('contract_version') != CONTRACT_VERSION or m.get('audit_status') != 'completed' for m in media_audits),
                'description': '；'.join(coverage_notes)},
            'incomplete_with_confirmed_risk': bool(findings) and not complete}
