"""Task-bound child-owned continuation storage and bounded public receipts."""
import json
import os
import re
from pathlib import Path

from .crawler_child_outputs import _directory
from .crawler_child_runtime import child_environment, child_process_options
from .config import settings


def prepare_continuation(scope_id, query_id, batch_id):
    if not all(isinstance(v, str) and re.fullmatch(r'[0-9a-f]{64}', v)
               for v in (scope_id, query_id, batch_id)):
        raise ValueError('invalid geographic continuation identity')
    child_environment()  # Use the existing provisioned child state boundary.
    options = child_process_options()
    uid, gid = options.get('user', os.getuid()), options.get('group', os.getgid())
    parent_path = Path(settings.crawler_camoufox_state_root).absolute() / 'outputs'
    parent = _directory(parent_path)
    name = 'geographic-' + scope_id
    try:
        try:
            os.mkdir(name, 0o700, dir_fd=parent)
        except FileExistsError:
            created = False
        else:
            created = True
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        try:
            if created and os.geteuid() == 0:
                os.fchown(fd, uid, gid)
            st = os.fstat(fd)
            if st.st_uid != uid or st.st_mode & 0o077:
                raise ValueError('geographic continuation directory ownership mismatch')
        finally:
            os.close(fd)
    finally:
        os.close(parent)
    return dict(state_path=str(parent_path / name / 'continuation.sqlite'),
                scope_id=scope_id, query_id=query_id, batch_id=batch_id)


def read_continuation_receipt(save_root, expected):
    receipts = []
    for path in (Path(save_root) / 'douyin' / 'collection_status').glob('*geographic_summary.json'):
        if path.is_symlink() or path.stat().st_size > 16384:
            raise ValueError('unsafe geographic continuation receipt')
        value = json.loads(path.read_text())
        if all(value.get(k) == expected[k] for k in ('scope_id', 'query_id', 'batch_id')):
            receipts.append(value)
    if not receipts or any(r != receipts[0] for r in receipts):
        raise ValueError('missing or conflicting geographic continuation receipt')
    result = receipts[0]
    if result.get('status') != 'complete' or type(result.get('exhausted')) is not bool or type(result.get('count')) is not int or result['count'] < 0:
        raise ValueError('incomplete geographic continuation receipt')
    if expected.get('version') == 'dy-geographic-continuation-v3':
        validate_recovery_continuation_receipt(result, expected)
    return result


def prepare_recovery_continuation(scope_id, query_id, batch_id, *, auth_generation):
    """Allocate a new protocol store; old v2 records are never rewritten."""
    from .crawler_read_operation import current_read_operation
    operation = current_read_operation()
    if operation is None or operation.identity.phase != 'search':
        raise ValueError('geographic continuation requires current search READ')
    if not isinstance(auth_generation, str) or not auth_generation:
        raise ValueError('geographic account generation required')
    options = prepare_continuation(scope_id, query_id, batch_id)
    options['state_path'] = str(Path(options['state_path']).with_name('continuation-v3.sqlite'))
    return dict(options, version='dy-geographic-continuation-v3',
                read_identity=dict(operation.identity.__dict__), auth_generation=auth_generation,
                cursor_compatibility='unknown')


def validate_recovery_continuation_receipt(result, expected):
    """Bind public session evidence to the exact child READ, never a directory."""
    if (result.get('status') != 'complete' or type(result.get('count')) is not int or result['count'] < 0
            or type(result.get('exhausted')) is not bool
            or result.get('version') != 'dy-geographic-continuation-v3'
            or result.get('read_identity') != expected['read_identity']
            or result.get('account_id') != expected['read_identity']['account_id']
            or result.get('auth_generation') != expected['auth_generation']
            or not isinstance(result.get('session_id'), str)
            or re.fullmatch(r'[0-9a-f]{64}', result['session_id']) is None
            or any(result.get(k) != expected[k] for k in ('scope_id', 'query_id', 'batch_id'))):
        raise ValueError('geographic recovery receipt identity mismatch')
    continuity, aggregate = result.get('continuity'), result.get('aggregate')
    if (not isinstance(continuity, dict)
            or set(continuity) != {'mode', 'reason', 'source_session_id', 'unused_old_page_disposition'}
            or not isinstance(aggregate, dict) or set(aggregate) != {'search_requests', 'author_requests'}
            or any(type(aggregate.get(key)) is not int or aggregate[key] < 0
                   for key in ('search_requests', 'author_requests'))):
        raise ValueError('geographic recovery continuity evidence missing')
    if continuity['mode'] == 'initial':
        valid = (continuity['reason'] == '' and continuity['source_session_id'] is None
                 and continuity['unused_old_page_disposition'] == 'none')
    else:
        source = continuity['source_session_id']
        valid = (continuity['mode'] == 'restart_degraded'
                 and continuity['reason'] in {'cursor_compatibility_unverified', 'cursor_rejected', 'unfinished_item_retired', 'empty_result_restart'}
                 and isinstance(source, str) and re.fullmatch(r'[0-9a-f]{64}', source) is not None
                 and continuity['unused_old_page_disposition'] == 'retained_not_reused')
        # This App has no production cross-account cursor compatibility issuer.
        # A caller-supplied verified flag must never become trusted evidence.
    if not valid:
        raise ValueError('unsupported geographic continuity claim')
    return result
