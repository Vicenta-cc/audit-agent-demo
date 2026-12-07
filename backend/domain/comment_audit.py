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
