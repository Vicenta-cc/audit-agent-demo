"""Three real Worker processes / shared stores. External read/model/probe responses only are fixtures."""
from pathlib import Path
from dataclasses import asdict
import os,json,time,sqlite3,subprocess,traceback
import multiprocessing
import pytest
from test_investigation_creation_conversation import creation_stack
from test_ruleset_proposal_presentation import content
from test_execution_continuity_pipeline import build_workflow
E=None
REAL_POPEN=subprocess.Popen

def emit(event,**kw):
 with (E/f'joint-events-{os.getpid()}.jsonl').open('a') as f:f.write(json.dumps(dict(event=event,wall=time.time(),pid=os.getpid(),**kw),default=str)+'\n')

@pytest.fixture
def ordinary_confirmed(creation_stack,content,monkeypatch,tmp_path):
 from backend.audit_agent.config import settings
 from backend.application_auth.store import AuthStore
 from backend.task_admission.store import AdmissionStore
 from backend.investigation_creation.principal import Principal
 from backend.audit_agent.task_settings import TaskSettingsStore
 from test_geographic_runtime_freeze import _adapter,_command
 import test_unified_draft_configuration as helpers
 import test_investigation_creation_conversation as turns
 from crawler_auth_fixtures import mark_camoufox_login_verified
 global E
 E=tmp_path/'joint-events';E.mkdir()
 s=creation_stack; store=s['creation_store'];accounts=s['app_service'].resource_service.crawler_account_store
 for k,v in {'app_auth_mode':'required','app_auth_db':store.db_path,'triage_mode':'select','task_execution_capacity':3,'task_analysis_capacity':3,'task_resource_lock_dir':tmp_path/'locks','crawler_browser_profile_root':tmp_path/'profiles','request_scheduler_db':tmp_path/'requests.db'}.items():monkeypatch.setattr(settings,k,v)
 auth=AuthStore(store.db_path,activation_mode='created_at')
 from backend.application_auth.service import ApplicationAuthService
 auth_service=ApplicationAuthService(auth)
 s['app_service'].resource_service.crawler_account_authorizer=auth_service.can_use_crawler_account
 s['app_service'].resource_service.configuration_resolver.crawler_account_authorizer=auth_service.can_use_crawler_account
 store.admission=AdmissionStore(store.db_path,auth_db=store.db_path,account_db=s['resource_db'],enabled=True)
 task=TaskSettingsStore(s['resource_db']);task.save({'max_total_notes':1,'analyze_limit':1,'max_comments':0},task.get()['revision'])
 # Existing platform fixture accounts remain private and unassigned; no real profiles.
 with accounts._connect() as db:db.execute("UPDATE crawler_accounts SET access_scope='private'")
 users=[];runs=[]
 original_run=helpers.run
 for lane in range(3):
  user=auth.create_user(username=f'joint-user-{lane}',password='Offline-Only-593!',activation_mode='created_at');p=Principal(user['id']);users.append(p.id)
  for name in 'ABC':
   a=accounts.create(platform='dy',display_name=f'{lane}-{name}');accounts.save_auth_state(a['id'],'synthetic-fixture-ciphertext');mark_camoufox_login_verified(accounts,a['id'])
   with accounts._connect() as db:db.execute("UPDATE crawler_accounts SET access_scope='private' WHERE id=?",(a['id'],))
   auth.register_crawler_account(a['id'],p.id)
  monkeypatch.setattr(helpers,'P',p);monkeypatch.setattr(turns,'Principal',lambda *a, p=p,**kw:p)
  s['principals'].current=p
  monkeypatch.setattr(helpers,'run',lambda stack,body,lane=lane:original_run(stack,body,client_message_id=f'joint-message-{lane}'))
  if lane == 1:
   from backend.investigation_creation.geographic_runtime import IsolatedGeographicCapability
   import test_geographic_execution_plan as geo
   monkeypatch.setattr(geo,'P',p)
   authority=geo.make_authority(s,content)
   IsolatedGeographicCapability(tmp_path).install(s['app_service'])
   draft={'id':authority['identity']['draft_id'],'current_revision':authority['identity']['revision']}
  else:
   first,ctx,manager,rule,word,args=helpers.prepare(s,content);args['platform']='dy'
   result,_,_=helpers.call(s,first['session_id'],args);assert result['status']=='ok',result
   draft=result['data']['draft']
  preview=s['app_service'].get_confirmation_preview(draft['id'],principal=p)
  if lane == 1: assert preview.geographic_strategy == 'geographic-mention-v1'
  cmd=_command({'draft_id':draft['id'],'revision':draft['current_revision']}).model_copy(update={'idempotency_key':f'joint-{lane}','expected_task_settings_revision':preview.task_settings_revision})
  run=s['app_service'].confirm_and_queue(cmd,principal=p);runs.append(run)
 adapter=_adapter(s);adapter.creation_store=store
 for run in runs:adapter.ensure_job(run)
 s['joint_runs']=runs
 emit('prepared',owners=users,runs=[r.id for r in runs],control=str(store.db_path),resources=str(s['resource_db']),locks=str(settings.task_resource_lock_dir))
 return adapter,adapter.verify_run_job(runs[0])

def test_three_workers_timeout_recovery_reports(request,creation_stack,content,tmp_path,monkeypatch,ordinary_confirmed):
 from backend.audit_agent.config import settings
 from backend.audit_agent.crawler_adapter import CrawlOutput
 from backend.audit_agent.crawler_read_operation import current_read_operation,CrawlerReadError
 from backend.audit_agent.crawler_child_runtime import authority_for
 from backend.investigation_creation.worker import InvestigationWorker
 from backend.audit_agent.crawler_route import route_contract
 route_contract()
 from tools.request_authority import AuthorityClient,ENV_FD
 worker,adapter,crawler,model,events,pipelines,reports,report_store=build_workflow(request,creation_stack,tmp_path,monkeypatch,'ordinary',lease_timeout=120)
 crawler.account_store=adapter.crawler_account_store
 crawler.media_crawler_dir=Path(os.environ["MEDIACRAWLER_DIR"])
 import backend.audit_agent.auth_state_cipher as cipher_module
 import backend.audit_agent.pipeline as pipeline_module
 monkeypatch.setattr(cipher_module,'auth_state_cipher',pipeline_module.auth_state_cipher)
 original_pipeline_run=pipeline_module.AuditPipeline.run
 def observed_run(self,*a,**kw):
  try:return original_pipeline_run(self,*a,**kw)
  except BaseException:
   emit('pipeline_exception',traceback=traceback.format_exc());raise
 monkeypatch.setattr(pipeline_module.AuditPipeline,'run',observed_run)
 for k,v in {'app_auth_mode':'required','app_auth_db':worker.store.db_path,'crawler_shared_exit_active_limit':2,'request_concurrency':1,'request_min_interval':2.,'task_execution_capacity':3,'task_analysis_capacity':3}.items():monkeypatch.setattr(settings,k,v)
 def restricted(cmd,*a,**kw):
  assert isinstance(cmd,list) and cmd[0] in ('ps','/bin/ps'),cmd
  return REAL_POPEN(cmd,*a,**kw)
 monkeypatch.setattr(subprocess,'Popen',restricted)
 ctx=multiprocessing.get_context('fork')
 route_ready=[ctx.Event(),ctx.Event()];release_routes=ctx.Event();c_wait=ctx.Event();db_locked=ctx.Event()
 heartbeat_window=ctx.Event();heartbeats=[ctx.Event(),ctx.Event()]
 original_heartbeat=type(worker.store).heartbeat_attempt
 def observed_heartbeat(self,run_id,claim_token,stamp,**kw):
  result=original_heartbeat(self,run_id,claim_token,stamp,**kw)
  if result and lane_id in (0,1) and heartbeat_window.is_set() and not release_routes.is_set():
   emit('confirmed_heartbeat_while_routes_held',lane=lane_id,run_id=run_id,stamp=stamp)
   heartbeats[lane_id].set()
  return result
 monkeypatch.setattr(type(worker.store),'heartbeat_attempt',observed_heartbeat)
 lane_id=-1
 replacing=False
 c_armed=False
 from backend.audit_agent.collection_recovery_runner import CollectionRecoveryRunner
 original_wait=CollectionRecoveryRunner._wait
 def observed_wait(self,reason):
  nonlocal c_armed
  if lane_id==2 and not c_armed:
   emit('c_capacity_wait',reason=reason);c_armed=True
  return original_wait(self,reason)
 monkeypatch.setattr(CollectionRecoveryRunner,'_wait',observed_wait)
 from backend.audit_agent.collection_recovery_store import CollectionRecoveryStore
 original_snapshot=CollectionRecoveryStore._snapshot
 def observed_snapshot(self):
  if lane_id==2 and c_armed and not c_wait.is_set():
   emit('c_required_snapshot');c_wait.set()
   assert db_locked.wait(15),'parent did not lock DB'
  try:return original_snapshot(self)
  except sqlite3.OperationalError as error:
   emit('native_read_error',code=getattr(error,'sqlite_errorcode',None));raise
 monkeypatch.setattr(CollectionRecoveryStore,'_snapshot',observed_snapshot)
 from backend.audit_agent.collection_recovery import Decision,Action
 original_decision=CollectionRecoveryRunner._decision
 def old_wait_once(self,state,attempt,excluded,**kw):
  if lane_id==2 and not replacing and attempt['phase']=='search':
   return Decision(Action.WAIT_AND_RESUME,'fault_scope_unconfirmed','classify_local_or_shared_failure')
  return original_decision(self,state,attempt,excluded,**kw)
 monkeypatch.setattr(CollectionRecoveryRunner,'_decision',old_wait_once)
 original_disposition=CollectionRecoveryStore.record_disposition
 def crash_after_old_wait(self,token,attempt_id,**kw):
  result=original_disposition(self,token,attempt_id,**kw)
  if lane_id==2 and not replacing and kw.get('reason')=='fault_scope_unconfirmed':
   state=self.snapshot();attempt=state['attempts'][attempt_id]
   assert attempt['status']=='settled' and attempt['read_result']['receipt']['cleanup_complete']
   from backend.audit_agent.account_operation_store import AccountOperationStore
   assert not AccountOperationStore(crawler.account_store).pending_for_job(
    adapter.job_id_for_run(self.run_id),creation_stack['joint_runs'][lane_id].owner_principal)
   (E/'historical-wait.json').write_text(json.dumps(dict(attempt_id=attempt_id,state=state)))
   emit('historical_wait_committed',run_id=self.run_id,attempt_id=attempt_id,claim=self.claim_token)
   os._exit(77)
  return result
 monkeypatch.setattr(CollectionRecoveryStore,'record_disposition',crash_after_old_wait)

 with sqlite3.connect(worker.store.db_path) as db:
  assert db.execute('PRAGMA journal_mode=DELETE').fetchone()[0]=='delete'
 counts={}
 def read(phase,kw,key=None):
  op=current_read_operation();assert op is not None,'new recovery READ protocol must be active'
  if lane_id==2:assert release_routes.is_set(),'C READ began before resource release'
  route=kw['route_context'];snap=route.snapshot
  emit('route_start',read_token=op.identity.operation_token,account=kw['account_id'],operation=snap.operation_id,phase=phase)
  route.route_operation_store.ack(snap.operation_id,owner_id=snap.owner_id,lease_version=snap.lease_version,snapshot_digest=snap.snapshot_digest,context_id=snap.context_id)
  if phase=='search' and lane_id in (0,1) and not route_ready[lane_id].is_set():
   route_ready[lane_id].set();emit('route_held_barrier',lane=lane_id)
   assert release_routes.wait(30),'parent did not release Routes'
  owner=authority_for(route);env=dict(owner.env);env[ENV_FD]=str(os.dup(int(env[ENV_FD])));owner.bind_child(os.getpid());client=AuthorityClient(snap,env=env)
  try:
   client.call('initialize');client.call('authorize_pinned_context')
   while True:
    grant=client.call('reserve',{'operation':'search' if phase=='search' else 'detail','lease_seconds':60})
    if grant['delay']==0:break
    emit('request_wait',seconds=grant['delay']);time.sleep(grant['delay'])
   client.call('consume',{'grant':grant['grant']});emit('request_consumed',phase=phase,account=kw['account_id'],operation_token=op.identity.operation_token,route=snap.operation_id,grant=grant['grant'])
   time.sleep(.3)
   client.call('release',{'scope_tokens':grant['scope_tokens']})
  finally:client.close()
  count=counts.get(phase,0);counts[phase]=count+1
  with sqlite3.connect(worker.store.db_path) as db:
   raw=db.execute('SELECT state FROM collection_recovery_runs WHERE run_id=?',(creation_stack['joint_runs'][lane_id].id,)).fetchone()
  state=json.loads(raw[0])
  prior=sorted((a for a in state['attempts'].values() if a['phase']=='search' and a['status']=='settled' and a.get('read_result')), key=lambda a:a['sequence'])
  r=state['plan']['short_retry_limit']
  failed=phase=='search' and len(prior)<2*(r+1)
  op.environment(kw['account_id'])
  record=dict(version=1,identity=asdict(op.identity),status='failed' if failed else 'success',kind='search_timeout' if failed else 'empty',scope='unknown',code='READ_TIMEOUT' if failed else 'READ_COMPLETE',cleanup_complete=True,producer_phase=phase,internal_startup_retries=0,effect='read')
  os.write(op.pass_fds[0],json.dumps(record).encode());op.capture_after_drain();op._adapter_returned=True
  emit('read_receipt',failed=failed,identity=asdict(op.identity),lane=lane_id)
  key=key or 'synthetic-'+str(lane_id)+'-'+kw['account_id']
  item=dict(aweme_id=key,title='独山子欠薪',desc='离线正常事件，无违规证据',user_id='offline-author',sec_uid='offline-sec-user',nickname='离线作者',follower_count=1,source_keyword=kw.get('keyword',kw.get('source_keyword','')))
  provenance=dict(schema_version=1,observation_id='offline-'+op.identity.operation_token,
   source_task_id=adapter.job_id_for_run(creation_stack['joint_runs'][lane_id].id),source_batch_id=kw.get('geographic_continuation',{}).get('batch_id','ordinary'),
   collected_at=time.time(),platform='dy',source_account_id=kw['account_id'],route_mode=snap.route_mode,
   proxy_id=snap.proxy_id,binding_revision=snap.binding_revision,config_revision=snap.config_revision,
   observed_exit_ip=snap.observed_exit_ip,observed_exit_at=snap.observed_exit_at,exit_generation=snap.exit_generation,
   snapshot_digest=snap.snapshot_digest,operation_id=snap.operation_id,lease_id=snap.lease_id,
   lease_version=snap.lease_version,context_id=snap.context_id)
  item['collection_route_provenance']=provenance
  output=CrawlOutput('dy',[item],[],kw['save_root'])
  if kw.get('geographic_continuation'):
   options=kw['geographic_continuation']
   output.continuation={k:v for k,v in options.items() if k not in {'state_path','cursor_compatibility'}}
   output.continuation.update(status='complete',count=1,exhausted=False,next_page=1,search_id='offline',
    account_id=kw['account_id'],session_id='d'*64,
    continuity=dict(mode='restart_degraded' if prior else 'initial',reason='cursor_compatibility_unverified' if prior else '',
     source_session_id='e'*64 if prior else None,unused_old_page_disposition='retained_not_reused' if prior else 'none'),
    aggregate=dict(search_requests=len(prior)+1,author_requests=0))
   if not failed:
    # The external continuation producer returns its accumulated confirmed rows.
    # Real cross-session continuation persistence is separately covered by the
    # independent-process test_geographic_protocol_roundtrip contract test.
    confirmed={}
    for previous in prior:
     saved=json.loads(Path(previous['read_result']['output_ref']).read_text())
     for row in (saved.get('output') or {}).get('contents',[]):
      confirmed.setdefault(row['aweme_id'],row)
    confirmed.setdefault(item['aweme_id'],item)
    output.contents=list(confirmed.values());output.continuation['count']=len(output.contents)
  if failed:
   error=CrawlerReadError(op);error.partial_output=output;raise error
  return output
 monkeypatch.setattr(crawler,'run_search',lambda **kw:read('search',kw))
 monkeypatch.setattr(crawler,'run_detail',lambda platform='dy',key=None,**kw:read('detail',kw,key or kw.get('content_id')),raising=False)
 children=[]
 def cleanup_children():
  for pid in children:
   try:
    done,_=os.waitpid(pid,os.WNOHANG)
    if not done:os.kill(pid,15);os.waitpid(pid,0)
   except ChildProcessError:pass
 request.addfinalizer(cleanup_children)
 def launch(lane,replacement=False):
  nonlocal lane_id,replacing
  pid=os.fork()
  if pid==0:
   lane_id=lane
   replacing=replacement
   try:
    child=InvestigationWorker(worker.store,execution_adapter=adapter,report_adapter=worker.report_adapter,session_adapter=worker.session_adapter,worker_id=f'offline-joint-{lane}-{os.getpid()}',heartbeat_interval_seconds=2,lease_timeout_seconds=120)
    emit('worker_start',lane=lane,control=str(child.store.db_path),locks=str(settings.task_resource_lock_dir))
    result=child.run_once();emit('worker_result',result=None if result is None else result.model_dump(mode='json'),counts=counts)
    os._exit(0 if result and result.status.value=='PUBLISHED' else 2)
   except BaseException:
    emit('worker_error',traceback=traceback.format_exc());os._exit(3)
  children.append(pid)
 for lane in range(3):
  if lane>0: assert route_ready[lane-1].wait(20),'preceding Worker did not hold its Route'
  launch(lane)
 assert c_wait.wait(20),'C did not reach actual capacity wait'
 # Parent is an independent process from all three Workers. This is a real
 # SQLite lock, not a synthesized OperationalError or a patched DB result.
 locker=sqlite3.connect(worker.store.db_path,timeout=5)
 locker.execute('BEGIN EXCLUSIVE');emit('native_exclusive_lock_acquired');db_locked.set()
 time.sleep(.3)
 locker.rollback();locker.close();emit('native_exclusive_lock_released')
 heartbeat_window.set()
 assert all(event.wait(8) for event in heartbeats),'A/B heartbeat failed during C wait'
 emit('both_heartbeats_confirmed_before_resource_release')
 release_routes.set();emit('route_barrier_released')
 statuses={};deadline=time.monotonic()+240
 while len(statuses)<len(children) and time.monotonic()<deadline:
  for pid in children:
   if pid in statuses:continue
   done,status=os.waitpid(pid,os.WNOHANG)
   if done:
    statuses[pid]=os.waitstatus_to_exitcode(status)
    if statuses[pid]==77:
     assert pid==children[2] and len(children)==3
     # Only the killed fixture claim is made stale; real admission/recovery
     # must obtain the replacement claim and execution lease itself.
     with sqlite3.connect(worker.store.db_path) as db:
      db.execute("UPDATE investigation_runs SET heartbeat_at='2000-01-01T00:00:00+00:00' WHERE id=?",
       (creation_stack['joint_runs'][2].id,))
     launch(2,True)
    continue
  time.sleep(.5)
 for pid in children:
  if pid not in statuses:
   os.kill(pid,15);_,status=os.waitpid(pid,0);statuses[pid]=os.waitstatus_to_exitcode(status)
 emit('final',statuses=statuses,runs=[worker.store.get_run_for_worker(r.id).model_dump(mode='json') for r in creation_stack['joint_runs']])
 assert sorted(statuses.values())==[0,0,0,77],statuses

 events=[]
 for pid in children:
  events.extend(json.loads(line) for line in (E/f'joint-events-{pid}.jsonl').read_text().splitlines())
 results=[e for e in events if e['event']=='worker_result']
 assert len(results)==3
 assert {e['result']['id'] for e in results}=={r.id for r in creation_stack['joint_runs']}
 assert len({e['result']['report_version_id'] for e in results})==3
 assert all(e['counts']['search']>=2 and e['counts']['detail']==1 for e in results)
 receipts=[e for e in events if e['event']=='read_receipt']
 assert len({e['identity']['operation_token'] for e in receipts})==len(receipts)
 with sqlite3.connect(report_store.db_path) as db:
  assert db.execute('SELECT count(*) FROM report_versions').fetchone()[0]==3
 emit('exact_original_work_and_report_counts_verified',reports=3,searches=sum(e['identity']['phase']=='search' for e in receipts),details=sum(e['identity']['phase']=='detail' for e in receipts))

 # Read the actual durable protocol, not only the producer's success log.
 historical=json.loads((E/'historical-wait.json').read_text())
 with sqlite3.connect(worker.store.db_path) as db:
  states={run.id:json.loads(db.execute('SELECT state FROM collection_recovery_runs WHERE run_id=?',(run.id,)).fetchone()[0])
          for run in creation_stack['joint_runs']}
  for lane,run in enumerate(creation_stack['joint_runs']):
   job_id=adapter.job_id_for_run(run.id)
   assert adapter.audit_result_store.list_results(job_id=job_id)['total']==1
   assert adapter.ingestion_store.stats_for_task(job_id)['completed_analysis_count']==1
   published=worker.store.get_run_for_worker(run.id)
   assert len(report_store.get_frontend_report(published.report_version_id)['posts'])==1
   state=states[run.id];r=state['plan']['short_retry_limit']
   attempts=sorted(state['attempts'].values(),key=lambda a:a['sequence'])
   reads=[a for a in attempts if a.get('read_result')]
   searches=[a for a in reads if a['phase']=='search']
   details=[a for a in reads if a['phase']=='detail']
   assert len(searches)==2*(r+1)+1 and len(details)==1
   ids=[a['account_id'] for a in searches]
   assert len(set(ids))==3 and len(set(ids[:r+1]))==1 and len(set(ids[r+1:2*(r+1)]))==1
   assert len({ids[0],ids[r+1],ids[-1]})==3
   assert state['local_retries']==2*r and state['launches']==len(reads)
   assert all(a['status']=='settled' for a in reads)
   assert all(a['read_result']['receipt']['code']=='READ_TIMEOUT' for a in searches[:-1])
   assert all(a['read_result']['receipt']['code']=='READ_COMPLETE' for a in (searches[-1],details[0]))
   expected_keys={row['aweme_id'] for search in searches
                  for row in json.loads(Path(search['read_result']['output_ref']).read_text())['output']['contents']}
   assert len(expected_keys)==3
   first_page=json.loads(Path(searches[0]['read_result']['output_ref']).read_text())['output']['contents'][0]
   delivered=json.loads(Path(details[0]['read_result']['output_ref']).read_text())['output']['contents'][0]
   if lane!=1:
    candidate_files=list((settings.outputs_dir/job_id/'crawler'/'candidates').glob('*/candidates.json'))
    assert len(candidate_files)==1
    candidate_rows=json.loads(candidate_files[0].read_text())['candidates']
    candidate_keys={row['content_key'] for row in candidate_rows}
    assert len(candidate_keys)==len(candidate_rows)==3
    assert candidate_keys==expected_keys
    assert first_page['aweme_id'] in candidate_keys
    assert delivered['aweme_id'] in candidate_keys
   assert first_page['collection_route_provenance']['source_account_id']==searches[0]['account_id']
   assert delivered['collection_route_provenance']['source_account_id']==details[0]['account_id']
   if lane==1:
    aggregate=json.loads(Path(searches[-1]['read_result']['output_ref']).read_text())['output']
    aggregate_keys={row['aweme_id'] for row in aggregate['contents']}
    assert len(aggregate_keys)==len(aggregate['contents'])==3
    assert aggregate_keys==expected_keys
    assert aggregate['contents'][0]==first_page
    assert aggregate['continuation']['aggregate']['search_requests']==len(searches)
    assert aggregate['continuation']['continuity']['mode']=='restart_degraded'
   permitted={a['account_id'] for a in reads}
   assert permitted==set(state['plan']['eligible_accounts'])
   with sqlite3.connect(creation_stack['creation_store'].db_path) as auth_db:
    for account in permitted:
     assert auth_db.execute('SELECT 1 FROM crawler_account_owners WHERE account_id=? AND owner_user_id=?',
                            (account,run.owner_principal)).fetchone()
   for a in reads:
    receipt=a['read_result']['receipt']
    assert receipt['identity']['account_id']==a['account_id']
    assert receipt['identity']['operation_token']==a['account_operation_token']
  resumed=states[creation_stack['joint_runs'][2].id]
  original=historical['state']['attempts'][historical['attempt_id']]
  current=resumed['attempts'][historical['attempt_id']]
  assert {key:current[key] for key in original}==original
  assert current['disposition_resolution']['reason']=='search_timeout_reconciled'
  assert current['disposition_resolution']['resolved_by_claim']!=original['settled_by_claim']
  assert resumed['plan']==historical['state']['plan']
  assert db.execute('SELECT protocol FROM collection_recovery_runs WHERE run_id=?',
                    (creation_stack['joint_runs'][2].id,)).fetchone()[0]==2
 consumed=[e for e in events if e['event']=='request_consumed']
 assert len(consumed)==len(receipts)
 assert {e['operation_token'] for e in consumed}=={e['identity']['operation_token'] for e in receipts}
 assert len({e['grant'] for e in consumed})==len(consumed)
 with sqlite3.connect(settings.request_scheduler_db) as db:
  persisted={row[0] for row in db.execute('SELECT grant FROM crawler_authority_ledger WHERE consumed=1')}
 assert persisted=={e['grant'] for e in consumed}
 assert any(e['event']=='native_read_error' and e['code']==sqlite3.SQLITE_BUSY for e in events)
 assert len([e for e in events if e['event']=='historical_wait_committed'])==1
 emit('durable_recovery_verified',launches=[state['launches'] for state in states.values()],
      retry_debits=[state['local_retries'] for state in states.values()],request_grants=len(persisted))
