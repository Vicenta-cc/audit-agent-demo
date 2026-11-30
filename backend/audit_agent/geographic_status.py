"""Public, bounded geographic progress and completion checks (no raw evidence)."""
from collections import OrderedDict
from contextlib import closing
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sqlite3
from threading import Lock

from .geographic_recovery import snapshot_resume_blocker
from .scoped_selection import selection_entry


# Workspace polling and the selection drawer must share verification. Never
# cache raw evidence, or trust a stored digest without checking the actual bytes.
_projection_lock = Lock()
_projection_cache = OrderedDict()


def _verified_projection(db_path, execution_id, plan_digest):
    from .geographic_execution_store import GeographicExecutionStore
    from .geographic_storage import is_segmented

    uri = Path(db_path).resolve().as_uri() + '?mode=ro'
    with _projection_lock:
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute('BEGIN')
            if is_segmented(db, execution_id):
                return GeographicExecutionStore.read_connection(
                    db, execution_id, plan_digest, _project_state
                )
            row = db.execute('SELECT rowid FROM geographic_executions WHERE execution_id=?',
                             (execution_id,)).fetchone()
            if row is None:
                raise ValueError('geographic state missing')
            with db.blobopen('geographic_executions', 'snapshot', row[0], readonly=True) as blob:
                checksum = hashlib.sha256()
                while chunk := blob.read(1024 * 1024):
                    checksum.update(chunk)
                key = (uri, execution_id, plan_digest, checksum.digest())
                if key in _projection_cache:
                    _projection_cache.move_to_end(key)
                    return _projection_cache[key]
                blob.seek(0)
                state = json.loads(blob.read())
        plan = state['plan']
        validator = object.__new__(GeographicExecutionStore)
        validator.expected_binding = plan['binding'] | plan['runtime_binding']
        validator.expected_plan_digest = plan_digest
        validator._validate_snapshot(state, execution_id, digest_function=validator._streamed_digest)
        result = _project_state(state)
        del state
        _projection_cache[key] = result
        if len(_projection_cache) > 4:
            _projection_cache.popitem(last=False)
        return result


def geographic_resume_blocker(job, db_path):
    """Read persisted execution evidence before offering or dispatching a resume.

    Old failures without preflight evidence remain blocked. This performs no
    network probes, creates no tables and never repairs a snapshot in place.
    """
    if not job.get('geographic_plan'):
        return ''
    summary = (job.get('control') or {}).get('geographic_selection')
    if not summary:
        # A pre-admission failure has not yet created a geographic execution.
        return ''
    try:
        binding, runtime, blocker, _ = _verified_projection(
            db_path, summary['execution_id'], summary['plan_digest'])
        raw_plan = job['geographic_plan']
        identity = raw_plan['identity']
        if (runtime['job_id'] != job['id'] or runtime['p2_plan_digest'] != raw_plan['plan_digest']
                or binding != {'owner': identity['owner'], 'session': identity['session_id'],
                               'draft': identity['draft_id'], 'revision': identity['revision']}):
            return 'geographic_state_reconciliation_required'
        return blocker
    except (sqlite3.Error, OSError, ValueError, KeyError, TypeError):
        return 'geographic_state_reconciliation_required'


def classify_geographic_status(report, *, collection_finalized=False):
    if not isinstance(report, dict):
        return {'status':'incomplete', 'reason':'geographic_state_missing'}
    if not isinstance(report.get('unfinished_queries'), list) or not isinstance(report.get('reasons'), list):
        return {'status':'incomplete', 'reason':'geographic_state_invalid'}
    if report.get('geographic_evaluation_pending') or 'geographic_evaluation_pending' in report['reasons']:
        return {'status':'incomplete', 'reason':'geographic_evaluation_pending'}
    if report.get('unfinished_queries') and not collection_finalized:
        return {'status':'incomplete', 'reason':'geographic_queries_unfinished'}
    for key in ('reserved','collected','handed_off','collected_not_delivered'):
        if type(report.get(key)) is not int or report[key] < 0:
            return {'status':'incomplete', 'reason':'geographic_state_invalid'}
    if report['reserved'] or 'awaiting_reconciliation' in report.get('reasons', []):
        return {'status':'incomplete', 'reason':'geographic_receipt_pending'}
    if report['collected_not_delivered'] or report['collected'] != report['handed_off']:
        return {'status':'incomplete', 'reason':'geographic_delivery_pending'}
    reasons = report['reasons']
    if 'capture_requires_reconciliation' in reasons or 'awaiting_account_resolution' in reasons:
        return {'status':'incomplete', 'reason':'geographic_execution_incomplete'}
    stopped = any(reason in reasons for reason in (
        'paused', 'query_failed', 'collection_failed', 'auth_exhausted', 'auth_no_replacement'))
    if stopped or report['unfinished_queries']:
        if collection_finalized and report['handed_off'] > 0:
            return {'status':'partial', 'reason':'collection_finalized'}
        return {'status':'incomplete', 'reason':'geographic_execution_incomplete'}
    return {'status':'ready' if report['handed_off'] else 'empty',
            'reason':'geographic_complete' if report['handed_off'] else 'no_eligible_geographic_content'}


def geographic_completion_failure(report, *, collection_finalized=False):
    classification = classify_geographic_status(report, collection_finalized=collection_finalized)
    if classification['status'] == 'incomplete':
        if classification['reason'] == 'geographic_evaluation_pending':
            return classification['reason'], '部分帖子地域预筛未完成，已保留待判定记录，报告暂不能完成。'
        return classification['reason'], '地域采集或交付尚未完成，请先核对执行记录。'
    return None


def selection_page(service, run_id, principal, *, offset=0, limit=50, tier=None):
    """Authorize before accessing a known Job DB; never accept caller paths."""
    from backend.investigation_creation.contracts import parse_confirmed_configuration_snapshot
    from backend.investigation_creation.scope_search_plan import parse_confirmed_scope_search_plan
    from .geographic_bridge import project_plan
    from backend.investigation_creation.adapters import AuditPipelineExecutionAdapter
    run = service.store.get_run(run_id, principal=principal.id)
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("invalid pagination")
    if tier is not None and tier not in {"local","province_unknown","ip_only","other_region","unresolved","conflict"}:
        raise ValueError("invalid geographic tier")
    snapshot = parse_confirmed_configuration_snapshot(run.confirmed_configuration)
    raw_plan = snapshot.execution.geographic_plan
    if not raw_plan:
        return {'run_id':run.id, 'status':'not_applicable', 'items':[], 'total':0, 'offset':offset, 'limit':limit}
    strategy = raw_plan['inputs']['p3_inputs'].get('geographic_strategy')
    pending_extra = {'geographic_strategy': strategy} if strategy else {}
    if not run.job_id:
        return {'run_id':run.id, 'status':'pending', **pending_extra, 'items':[], 'total':0, 'offset':offset, 'limit':limit}
    if run.job_id != AuditPipelineExecutionAdapter.job_id_for_run(run.id):
        raise ValueError("geographic Run/Job identity mismatch")
    identity = raw_plan["identity"]
    if (identity["owner"], identity["draft_id"], identity["revision"]) != (run.owner_principal, run.draft_id, run.draft_revision):
        raise ValueError("geographic Run identity mismatch")
    job_store = service.run_projector.job_store
    job = job_store.get(run.job_id)
    if not job or job.get('owner_user_id') != run.owner_principal or job.get('geographic_plan') != raw_plan:
        raise ValueError('geographic Run/Job binding mismatch')
    AuditPipelineExecutionAdapter._validate_job_payload(job, snapshot.execution.model_dump(mode="json"))
    summary = deepcopy((job.get('control') or {}).get('geographic_selection'))
    if not summary:
        return {'run_id':run.id, 'status':'pending', **pending_extra, 'items':[], 'total':0, 'offset':offset, 'limit':limit}
    p2 = parse_confirmed_scope_search_plan(raw_plan, expected_identity=raw_plan['identity'], expected_digest=raw_plan['plan_digest'])
    expected = project_plan(p2, execution_id=summary['execution_id'],run_id=run.id,job_id=run.job_id,config_hash=snapshot.config_hash)
    if summary.get('plan_digest') != expected['plan_digest']:
        raise ValueError('geographic summary binding mismatch')
    binding, runtime, _, rows = _verified_projection(
        job_store.db_path, expected['execution_id'], expected['plan_digest'])
    if binding | runtime != expected['binding'] | expected['runtime_binding']:
        raise ValueError('trusted runtime binding mismatch')
    if tier is not None:
        rows = [row for row in rows if row['geo_tier'] == tier]
    extra = {'geographic_strategy': expected['geographic_strategy']} if 'geographic_strategy' in expected else {}
    keys = ('candidate_occurrences','geographic_evaluation_pending','reserved','collected','handed_off','collected_not_delivered','unfinished_queries','reasons')
    if extra:
        keys += ('queries',)
    return {'run_id':run.id, **classify_geographic_status(summary), **extra,
            'summary':{k:summary.get(k) for k in keys},
            'items':[dict(item) for item in rows[offset:offset+limit]], 'total':len(rows), 'offset':offset,'limit':limit}


def _project_state(state):
    plan = state['plan']
    return (plan['binding'], plan['runtime_binding'], snapshot_resume_blocker(state),
            _selection_rows(state))


def _selection_rows(state):
    rows = []
    queries = state['queries']
    if hasattr(queries, 'summary'):
        for query_id in queries:
            rows.extend(queries.summary(query_id)['selection_rows'])
        return rows
    definitions = {query['query_id']: query for query in state['plan']['queries']}
    for qid, query in queries.items():
        occurrences = query['occurrences']
        if query['status'] != 'evaluated' and query.get('capture'):
            occurrences = (o | query['evaluations'].get(o['occurrence_id'], {})
                           for o in query['capture']['occurrences'])
        for occurrence in occurrences:
            geo = occurrence.get('geo',{}).get('result',{})
            geo_tier = geo.get('geo_tier')
            score = occurrence.get('risk',{}).get('score',{})
            if (query['status'] == 'evaluated' and occurrence.get('province_hashtag_supplement')
                    and geo_tier in ('unresolved', 'ip_only') and score.get('band') == 'strong'):
                entry = selection_entry(state['plan'], definitions[qid], occurrence)
                geo_tier = entry.get('tier') or geo_tier
            rows.append({key:occurrence.get(key) for key in ('occurrence_id','query_id','content_key','rank','source_keyword')} |
                        {'geo_tier':geo_tier,'geo_status':geo.get('status'),
                         'risk_band':score.get('band'), 'risk_score':score.get('score'),
                         'evaluation_status':geo.get('evaluation_status'),
                         'pending_reason':'geographic_response_invalid'
                             if geo.get('evaluation_status') == 'invalid_response' else None})
            if state['plan'].get('geographic_strategy') == 'geographic-mention-v1':
                rows[-1]['round_index'] = definitions[qid]['round_index']
    return rows
