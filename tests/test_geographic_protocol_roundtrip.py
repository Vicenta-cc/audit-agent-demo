"""Separate-process Crawler store to App receipt validation, without a browser."""
import json
import os
from pathlib import Path
import subprocess
import sys

from backend.audit_agent import geographic_capture_state as state
from backend.audit_agent.crawler_read_operation import bind_read_operation


CHILD = '''import json,sys
from tools.geographic_continuation_v3 import ContinuationStore
options=json.loads(sys.stdin.read())
store=ContinuationStore(options)
try:
 store.begin(dict(account_id=options['read_identity']['account_id'],start_page=0,keyword='same',search_page_limit=3),1)
 store.start_page(3)
 store.save_page({'data':[]})
 old_seen=store.seen('old')
 key='old' if not old_seen else 'new'
 store.start_item(key,{'aweme_id':key},0)
 store.complete_item(key,{'aweme_id':key,'collection_route_provenance':{'source_account_id':options['read_identity']['account_id']}})
 store.advance(next_page=True,search_id='cursor-'+options['read_identity']['account_id'])
 store.complete_batch()
 result=store.summary()
 store.finish_success()
 print(json.dumps({'summary':result,'old_seen':old_seen,'items':list(store.items())}))
finally:store.close()
'''


def test_real_child_session_receipts_validate_in_app_across_account_switch(tmp_path, monkeypatch):
    crawler_root = Path(__file__).resolve().parents[2] / 'crawler'
    assert (crawler_root / 'tools/geographic_continuation_v3.py').is_file()
    monkeypatch.setattr(state, 'prepare_continuation', lambda scope, query, batch:
        dict(scope_id=scope, query_id=query, batch_id=batch, state_path=str(tmp_path/'continuation.sqlite')))
    summaries = []
    for index, account in enumerate(('A', 'B')):
        with bind_read_operation(operation_token='op-'+account, account_id=account, phase='search',
                                 attempt_id='read-'+account, payload_hash='hash-'+account):
            options = state.prepare_recovery_continuation('a'*64, 'b'*64, str(index+1)*64,
                                                          auth_generation='generation-'+account)
        env = dict(os.environ, MEDIACRAWLER_READ_RESULT_IDENTITY=json.dumps(options['read_identity']))
        env['PYTHONPATH'] = str(crawler_root) + os.pathsep + env.get('PYTHONPATH', '')
        child = subprocess.run([sys.executable, '-c', CHILD], input=json.dumps(options),
            text=True, capture_output=True, cwd=crawler_root, env=env, timeout=10)
        assert child.returncode == 0, child.stderr
        result = json.loads(child.stdout)
        receipt = result['summary']
        assert state.validate_recovery_continuation_receipt(receipt, options) == receipt
        assert result['old_seen'] == bool(index)
        assert receipt['aggregate']['search_requests'] == index + 1
        assert result['items'][0][1]['collection_route_provenance']['source_account_id'] == account
        summaries.append(receipt)
    first, second = summaries
    assert first['continuity']['mode'] == 'initial'
    assert second['continuity']['mode'] == 'restart_degraded'
    assert second['continuity']['source_session_id'] == first['session_id']
    assert first['session_id'] != second['session_id']


TIMEOUT_CHILD = '''import json,sys
from tools.geographic_continuation_v3 import ContinuationStore
from tools.read_result import ReadFailure
options=json.loads(sys.stdin.read())
account=options['read_identity']['account_id']
store=ContinuationStore(options)
try:
 store.begin(dict(account_id=account,start_page=0,keyword='same',search_page_limit=3),2)
 old_seen=store.seen('old')
 store.start_page(3)
 store.save_page({'data':[{'aweme_id':'old' if account=='A' else 'new'}]})
 key='old' if account=='A' else 'new'
 store.start_item(key,{'aweme_id':key},0 if account=='A' else 1)
 store.complete_item(key,{'aweme_id':key,'collection_route_provenance':{'source_account_id':account}})
 store.advance(next_page=True,search_id='cursor-'+account)
 if account=='A':
  store.start_page(3)
  store.save_page({'data':[{'aweme_id':'unfinished'}]})
  store.start_item('unfinished',{'aweme_id':'unfinished'},1)
  store.start_author_request(account,'author')
  assert store.reconcile_failure(ReadFailure('READ_TIMEOUT','search_timeout','unknown'))
  result={'items':list(store.items()),'session_id':store.query_id,'old_seen':old_seen}
 else:
  try:store.start_page(3)
  except ReadFailure as error:assert error.code=='SEARCH_PAGE_BUDGET_EXHAUSTED'
  else:raise AssertionError('cross-account page budget refilled')
  store.complete_batch()
  result={'summary':store.summary(),'items':list(store.items()),'old_seen':old_seen}
  store.finish_success()
 result['operations']=[dict(r) for r in store.db.execute('SELECT token,identity,status,result FROM geo_operations ORDER BY rowid')]
 result['unfinished']=[dict(r) for r in store.db.execute("SELECT status FROM geo_items WHERE content_id='unfinished'")]
 print(json.dumps(result))
finally:store.close()
'''


def test_real_child_timeout_preserves_confirmed_items_usage_and_old_identity(tmp_path, monkeypatch):
    crawler_root = Path(__file__).resolve().parents[2] / 'crawler'
    monkeypatch.setattr(state, 'prepare_continuation', lambda scope, query, batch:
        dict(scope_id=scope, query_id=query, batch_id=batch, state_path=str(tmp_path/'timeout.sqlite')))
    results = []
    for account in ('A', 'B'):
        with bind_read_operation(operation_token='timeout-op-'+account, account_id=account, phase='search',
                                 attempt_id='timeout-read-'+account, payload_hash='timeout-hash-'+account):
            options = state.prepare_recovery_continuation('a'*64, 'b'*64, 'c'*64,
                                                          auth_generation='generation-'+account)
        env = dict(os.environ, MEDIACRAWLER_READ_RESULT_IDENTITY=json.dumps(options['read_identity']))
        env['PYTHONPATH'] = str(crawler_root)
        child = subprocess.run([sys.executable, '-c', TIMEOUT_CHILD], input=json.dumps(options),
            text=True, capture_output=True, cwd=crawler_root, env=env, timeout=10)
        assert child.returncode == 0, child.stderr
        result = json.loads(child.stdout)
        if account == 'B':
            assert state.validate_recovery_continuation_receipt(result['summary'], options) == result['summary']
        results.append(result)
    first, second = results
    assert [key for key, _ in first['items']] == ['old']
    assert second['old_seen'] is True
    assert [(key, item['collection_route_provenance']['source_account_id']) for key, item in second['items']] == [('old', 'A'), ('new', 'B')]
    receipt = second['summary']
    assert receipt['count'] == 2 and receipt['aggregate'] == {'search_requests': 3, 'author_requests': 1}
    assert receipt['continuity']['mode'] == 'restart_degraded'
    assert receipt['continuity']['reason'] == 'unfinished_item_retired'
    assert receipt['continuity']['source_session_id'] == first['session_id']
    assert second['unfinished'] == [{'status': 'abandoned'}]
    assert second['operations'][0] == first['operations'][0]
    assert [op['status'] for op in second['operations']] == ['failed', 'complete']
    assert json.loads(second['operations'][0]['identity'])['account_id'] == 'A'
    assert json.loads(second['operations'][1]['identity'])['account_id'] == 'B'
    assert json.loads(second['operations'][0]['result'])['code'] == 'READ_TIMEOUT'
