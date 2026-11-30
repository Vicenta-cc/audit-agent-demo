"""Chat rounds are projections of committed creation operations, not model history.

Use the existing transactional draft/receipt relationship as the single source of
membership. Reading an older draft never changes which round is current.
"""
import json

from .errors import ConfigurationValidationError, PrincipalAccessDeniedError

TOOL_NAMES = frozenset({'copy_investigation_draft', 'list_investigation_rounds'})


# Both round projection and monitor grouping use this same committed membership.
# Legacy receipts count only successful revision-one creations.
_MEMBERSHIPS = """
    WITH memberships AS (
        SELECT session_id, draft_id FROM draft_creation_operations
        WHERE principal=:principal AND state='CREATED'
          AND session_id IN (SELECT value FROM json_each(:session_ids))
        UNION
        SELECT session_id,
               CASE WHEN json_valid(response_json)
                    THEN json_extract(response_json, '$.data.draft.id') END
        FROM investigation_creation_tool_receipts
        WHERE principal=:principal AND status='SUCCEEDED'
          AND session_id IN (SELECT value FROM json_each(:session_ids))
          AND tool_name IN ('create_investigation_draft','use_ruleset_proposal')
          AND CASE WHEN json_valid(response_json) THEN
              json_extract(response_json,'$.status')='ok' AND
              json_extract(response_json,'$.data.draft.current_revision')=1 END
    )
"""


def draft_ids(connection, session_id, principal):
    rows = connection.execute(_MEMBERSHIPS + """
        SELECT d.id FROM investigation_drafts d
        JOIN memberships m ON m.draft_id=d.id
        WHERE d.owner_principal=:principal AND m.session_id=:session_id
        ORDER BY d.rowid
    """, {'principal': principal, 'session_id': session_id, 'session_ids': json.dumps((session_id,))})
    return [row[0] for row in rows]


def job_investigations(connection, session_ids, principal, job_ids):
    """Project authorized jobs into active, owned workspaces without loading runs.

    Number all committed drafts before filtering jobs, so an unstarted round or
    an inaccessible job cannot renumber the remaining child investigations.
    """
    session_ids, job_ids = tuple(session_ids), tuple(job_ids)
    if not session_ids or not job_ids:
        return {}
    rows = connection.execute(_MEMBERSHIPS + """
        , ordered_rounds AS (
            SELECT m.session_id, d.id, d.title,
                ROW_NUMBER() OVER (PARTITION BY m.session_id ORDER BY d.rowid) AS round_number,
                FIRST_VALUE(d.title) OVER (PARTITION BY m.session_id ORDER BY d.rowid) AS workspace_title
            FROM memberships m JOIN investigation_drafts d ON d.id=m.draft_id
            WHERE d.owner_principal=:principal
              AND m.session_id IN (SELECT value FROM json_each(:session_ids))
        )
        SELECT r.job_id, o.session_id, o.workspace_title, o.round_number, o.title
        FROM ordered_rounds o JOIN investigation_runs r ON r.draft_id=o.id
        WHERE r.owner_principal=:principal
          AND r.job_id IN (SELECT value FROM json_each(:job_ids))
        ORDER BY o.session_id, o.round_number
    """, {'principal': principal, 'session_ids': json.dumps(session_ids),
          'job_ids': json.dumps(job_ids)})
    result, ambiguous = {}, set()
    for job_id, session_id, workspace_title, number, title in rows:
        metadata = {'workspace_session_id': session_id,
                    'workspace_title': workspace_title or '调查会话',
                    'round_number': number, 'round_title': title}
        if job_id in result and result[job_id] != metadata:
            # Inconsistent historical links cannot establish one parent group.
            ambiguous.add(job_id)
        result[job_id] = metadata
    return {job_id: metadata for job_id, metadata in result.items() if job_id not in ambiguous}


def require_member(connection, session_id, principal, draft_id):
    if draft_id not in draft_ids(connection, session_id, principal):
        raise PrincipalAccessDeniedError('草案不属于当前会话。')


def guard_new_draft(connection, operation_id, principal):
    """Called inside the draft insert transaction; competing turns cannot race."""
    operation = connection.execute(
        'SELECT session_id FROM draft_creation_operations WHERE id=? AND principal=?',
        (operation_id, principal)).fetchone()
    if operation is None:
        raise PrincipalAccessDeniedError('创建操作不属于当前会话。')
    ids = draft_ids(connection, operation[0], principal)
    if len(ids) >= 20:
        raise ConfigurationValidationError('当前会话最多支持 20 轮调查。', code='ROUND_LIMIT_REACHED')
    for draft_id in ids:
        row = connection.execute('SELECT status FROM investigation_drafts WHERE id=?', (draft_id,)).fetchone()
        if row[0] == 'DRAFT':
            raise ConfigurationValidationError('本会话已有待确认草案，请继续编辑该草案。',
                code='EDITABLE_ROUND_EXISTS', details={'draft_id': draft_id})


def project(application, session_id, principal):
    with application.store._connect() as connection:
        ids = draft_ids(connection, session_id, principal.id)
    result = []
    for number, draft_id in enumerate(ids, 1):
        draft = application.store.get_draft(draft_id, principal=principal.id)
        run = application.find_run_for_draft(draft_id, principal=principal)
        result.append({'round_number': number, 'label': f'第{number}次调查',
            'draft_id': draft_id, 'title': draft.title, 'draft_revision': draft.current_revision,
            'draft_status': draft.status.value,
            'run': run.model_dump(mode='json', exclude={'report_session_id'}) if run else None})
    return tuple(result)


GUIDANCE = '''同一会话可开展多轮调查。用 list_investigation_rounds 查看各轮草案、任务和报告；
沿用已启动调查的配置时用 copy_investigation_draft 生成独立草案，再按需编辑、展示预览，取得明确确认后启动。
已有未确认草案时继续编辑它。原任务配置与报告不变；各轮实际配置以冻结版本为准。报告查询和资源编辑可自然切换。
'''
