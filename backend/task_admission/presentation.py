"""Project actions from durable task lifecycle, independently of quota charges."""

import json


def creator_delivery_resume(job, row):
    """Permit the recovery command, not a new READ or account acquisition."""
    from .execution import collection_recovery_protocol
    if (not row or row.get('kind') != 'investigation'
            or row.get('job_id') != job.get('id')
            or row.get('state') != 'RESERVED' or row.get('decision') != 'OPEN'
            or row.get('queue_state') != 'HELD'
            or job.get('platform') != 'dy' or job.get('crawl_mode') != 'creator'
            or (job.get('control') or {}).get('collection_recovery_reason')
                != 'creator_delivery_reconciliation_required'):
        return False
    payload = json.loads(row.get('payload_json') or '{}')
    return (collection_recovery_protocol(payload) == 1
            and payload.get('crawl_mode') == 'creator'
            and (payload.get('creator_url') or payload.get('creator_id'))
                == (job.get('creator_url') or job.get('creator_id')))


def admission_actions(actions, row):
    result = dict(actions)
    if not row:
        result["finish_collection"] = False
        return result
    unfinished = row["state"] == "RESERVED"
    ending = unfinished and row["decision"] == "CANCELLED"
    ended = not unfinished
    if ending or (ended and row["quota_policy"] == "accepted_v2"):
        result = {key: False for key in result}
    if row.get("queue_state") != "HELD" or row["decision"] != "OPEN":
        result["finish_collection"] = False
    action = json.loads(row.get("payload_json") or "{}").get("resume_action")
    resuming = unfinished and row["decision"] == "OPEN" and row.get("queue_state") in {"QUEUED", "RUNNING"} and bool(action)
    if resuming:
        for name in ("resume_crawl", "resume_analysis", "backfill_analysis"):
            result[name] = False
    result.update(
        resuming=resuming,
        finishing_collection=resuming and action == "finish_collection",
        end_task=unfinished and row["decision"] == "OPEN",
        ending=ending,
        ended=ended,
        delete_job=ended,
    )
    return result
