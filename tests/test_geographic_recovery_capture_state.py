"""Versioned summary rejects stale identity; no child, platform or runtime IO."""
from copy import deepcopy
import json

import pytest

from backend.audit_agent import geographic_capture_state as module
from backend.audit_agent.crawler_read_operation import bind_read_operation


def options(monkeypatch, tmp_path):
    monkeypatch.setattr(module, 'prepare_continuation', lambda scope, query, batch:
        dict(scope_id=scope, query_id=query, batch_id=batch, state_path=str(tmp_path/'continuation.sqlite')))
    with bind_read_operation(operation_token='operation', account_id='account', phase='search',
                             attempt_id='attempt', payload_hash='payload'):
        return module.prepare_recovery_continuation('a'*64, 'b'*64, 'c'*64, auth_generation='[1,1]')


def summary(expected):
    return {k:deepcopy(v) for k,v in expected.items() if k not in {'state_path', 'cursor_compatibility'}} | dict(
        account_id='account', session_id='d'*64, status='complete', exhausted=False, count=0,
        continuity=dict(mode='initial', reason='', source_session_id=None, unused_old_page_disposition='none'),
        aggregate=dict(search_requests=0, author_requests=0))


def publish(tmp_path, value):
    folder = tmp_path/'douyin/collection_status'
    folder.mkdir(parents=True)
    (folder/'one_geographic_summary.json').write_text(json.dumps(value))


def test_new_version_uses_separate_store_and_exact_current_read(monkeypatch,tmp_path):
    expected = options(monkeypatch,tmp_path)
    assert expected['state_path'].endswith('/continuation-v3.sqlite')
    assert expected['cursor_compatibility'] == 'unknown'
    value = summary(expected)
    publish(tmp_path,value)
    assert module.read_continuation_receipt(tmp_path,expected) == value


@pytest.mark.parametrize('field,value', [('read_identity',{}),('account_id','old-account'),
    ('auth_generation','old'),('version','dy-geographic-continuation-v2'),
    ('aggregate',dict(search_requests=True,author_requests=0)),('continuity',{}),
    ('count',True),('scope_id','other'),('session_id','not-a-session'),
    ('continuity',dict(mode='carry_verified',reason='verified_compatibility',source_session_id='e'*64,unused_old_page_disposition='retained_not_reused'))])
def test_new_receipt_rejects_stale_or_incomplete_proof(monkeypatch,tmp_path,field,value):
    expected = options(monkeypatch,tmp_path)
    result = summary(expected);result[field]=value
    publish(tmp_path,result)
    with pytest.raises(ValueError): module.read_continuation_receipt(tmp_path,expected)


def test_no_unbound_recovery_options(monkeypatch,tmp_path):
    with pytest.raises(ValueError, match='current search READ'):
        module.prepare_recovery_continuation('a'*64,'b'*64,'c'*64,auth_generation='1')
