"""Build the opt-in ordinary collector from one durable business/budget contract."""
import ast
from contextlib import closing
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace


def _crawler_default(crawler_root, name, minimum=0):
    """Read the selected producer's literal default without executing its code."""
    tree = ast.parse((Path(crawler_root) / 'config' / 'dy_config.py').read_text(encoding='utf-8'))
    values = [node.value for node in tree.body if isinstance(node, ast.Assign)
              and any(isinstance(target, ast.Name) and target.id == name
                      for target in node.targets)]
    if len(values) != 1:
        raise ValueError(f'one literal {name} default required')
    value = ast.literal_eval(values[0])
    if type(value) is not int or value < minimum:
        raise ValueError(f'{name} must be an integer >= {minimum}')
    return value


def _startup_retries(crawler_root):
    return _crawler_default(crawler_root, 'DY_PAGE_LOAD_RETRIES')


def _requested_contract(request, start_page, max_total_notes, crawler_concurrency):
    if getattr(request, 'crawl_mode', None) == 'creator':
        from urllib.parse import urlsplit
        from backend.task_admission.execution import collection_recovery_protocol
        payload = request.model_dump() if hasattr(request, 'model_dump') else vars(request)
        if collection_recovery_protocol(dict(payload, collection_recovery_protocol=1)) != 1:
            raise ValueError('invalid creator target or limits')
        target = payload.get('creator_url') or payload.get('creator_id')
        result = dict(platform='dy', crawl_mode='creator', creator_url=target,
            creator_id=urlsplit(target).path.rstrip('/').rsplit('/', 1)[-1],
            max_notes=request.max_notes, max_total_notes=max_total_notes,
            analyze_limit=request.analyze_limit,
            detail_comments=getattr(request, 'max_comments', 300),
            collect_comments=getattr(request, 'collect_comments', True),
            collect_media=getattr(request, 'collect_media', True),
            get_sub_comment=getattr(request, 'get_sub_comment', False),
            requested_concurrency=getattr(request, 'max_concurrency', crawler_concurrency),
            crawler_concurrency=crawler_concurrency,
            max_items_per_minute=getattr(request, 'max_items_per_minute', 5))
        if (type(max_total_notes) is not int or max_total_notes != request.max_total_notes
                or any(type(result[key]) is not int or result[key] < minimum for key, minimum in
                       (('detail_comments', 0), ('requested_concurrency', 1),
                        ('crawler_concurrency', 1), ('max_items_per_minute', 1)))
                or crawler_concurrency > result['requested_concurrency']
                or any(type(result[key]) is not bool for key in
                       ('collect_comments', 'collect_media', 'get_sub_comment'))):
            raise ValueError('invalid creator collection contract')
        return result
    if getattr(request, 'crawl_mode', None) == 'detail':
        from .creator_url import validate_post_url
        post_url = validate_post_url(getattr(request, 'platform', None), getattr(request, 'post_url', None))
        if (post_url != request.post_url or type(max_total_notes) is not int or max_total_notes != 1
                or any(type(getattr(request, key, None)) is not int or getattr(request, key) != 1
                       for key in ('max_notes', 'max_total_notes', 'analyze_limit'))):
            raise ValueError('invalid single-post target or limits')
        result = dict(platform='dy', crawl_mode='detail', post_url=post_url,
            content_key=post_url.rsplit('/', 1)[-1], max_total_notes=1,
            detail_comments=getattr(request, 'max_comments', 300),
            collect_comments=getattr(request, 'collect_comments', True),
            collect_media=getattr(request, 'collect_media', True),
            get_sub_comment=getattr(request, 'get_sub_comment', False),
            crawler_concurrency=crawler_concurrency,
            max_items_per_minute=getattr(request, 'max_items_per_minute', 5))
        if (any(type(result[key]) is not int or result[key] < minimum for key, minimum in
                (('detail_comments', 0), ('crawler_concurrency', 1), ('max_items_per_minute', 1)))
                or any(type(result[key]) is not bool for key in
                       ('collect_comments', 'collect_media', 'get_sub_comment'))
                or getattr(request, 'max_concurrency', crawler_concurrency) != crawler_concurrency):
            raise ValueError('invalid single-post collection contract')
        return result
    terms = list(dict.fromkeys(word.strip() for word in str(getattr(request, 'keyword', '') or '').split(',') if word.strip()))
    if not terms:
        raise ValueError('at least one keyword required')
    comments = getattr(request, 'max_comments', 300)
    comments = 300 if comments is None else int(comments)
    result = dict(terms=terms, per_keyword=max(1, int(getattr(request, 'max_notes', 1) or 1)),
        detail_comments=comments, collect_comments=bool(getattr(request, 'collect_comments', True)),
        collect_media=bool(getattr(request, 'collect_media', True)), start_page=int(start_page),
        max_total_notes=int(max_total_notes), crawler_concurrency=int(crawler_concurrency),
        max_items_per_minute=int(getattr(request, 'max_items_per_minute', 5) or 5),
        get_sub_comment=bool(getattr(request, 'get_sub_comment', False)),
        search_sort=str(getattr(request, 'search_sort', 'general') or 'general'),
        library_ids=[str(x).strip() for x in (getattr(request, 'library_ids', None) or []) if str(x).strip()],
        lexicon_category=str(getattr(request, 'lexicon_category', '') or '').strip(),
        prompt_profile_snapshot=getattr(request, 'prompt_profile_snapshot', None) or {})
    if (result['start_page'] < 0 or result['max_total_notes'] < 1 or result['crawler_concurrency'] < 1
            or result['detail_comments'] < 0 or result['max_items_per_minute'] < 1
            or not isinstance(result['prompt_profile_snapshot'], dict)):
        raise ValueError('invalid ordinary collection contract')
    return result


def _work_units(contract):
    if contract.get('crawl_mode') == 'detail':
        return 1
    if contract.get('crawl_mode') == 'creator':
        return contract['page_limit'] + contract['max_total_notes']
    # Each keyword selects at most this many details. Empty detail results do
    # not consume max_total_notes, so later keywords retain their full allowance.
    return len(contract['terms']) * (1 + min(contract['per_keyword'], contract['max_total_notes']))


def create_ordinary_recovery(pipeline, request, save_root, start_page, max_total_notes,
                             crawler_concurrency, preferred_id, check, on_account, on_verification):
    from .config import settings
    from .crawler_account_store import crawler_account_store
    from .auth_state_cipher import auth_state_cipher
    from .collection_recovery import BudgetPlan
    from .collection_recovery_store import CollectionRecoveryStore, RecoveryCommitUnknown
    from .collection_recovery_runner import CollectionRecoveryRunner, RecoveryDeferred
    from .ordinary_recovery_progress import OrdinaryRecoveryProgress
    from .on_demand_accounts import OnDemandAccountPool
    from backend.task_admission.execution import assert_collection_task, collection_recovery_protocol
    from backend.task_admission.store import AdmissionError

    execution = getattr(pipeline, '_admission_execution', None)
    health = getattr(pipeline, '_execution_health', None)
    if (execution is None or health is None or health.run_id != execution[1]
            or health.claim_token != execution[2]
            or Path(health.store.db_path).resolve() != execution[0].db_path.resolve()):
        raise RecoveryDeferred('ordinary_recovery_authority_mismatch')
    admission, run_id, _ = execution
    base = Path(save_root).expanduser().resolve()
    root = base / 'ordinary_recovery'
    progress_root = root / 'progress'
    recovery = CollectionRecoveryStore(admission.db_path, run_id, execution[2], local_health_check=health.check)
    runner = CollectionRecoveryRunner(None, recovery, health, root / 'reads',
        pipeline._recovery_route_operation, check, on_account=on_account, on_verification=on_verification)
    from .collection_recovery_setup import (install_recovery_schema, bootstrap_wait_policy,
                                             select_wait_policy)

    bootstrap_wait_policy(runner)
    runner.retry_check(check)
    runner.retry_check(health.checkpoint)
    row = runner.retry_check(lambda: assert_collection_task(pipeline.job_id, execution))
    payload = json.loads(row['payload_json'])
    detail = payload.get('crawl_mode') == 'detail'
    creator = payload.get('crawl_mode') == 'creator'
    if (row['kind'] != 'investigation' or collection_recovery_protocol(payload) != 1
            or payload.get('platform') != 'dy' or payload.get('geographic_plan')
            or getattr(request, 'platform', None) != 'dy'
            or getattr(request, 'crawl_mode', None) != payload.get('crawl_mode')
            or getattr(request, 'geographic_plan', None)):
        raise RecoveryDeferred('ordinary_recovery_not_enabled')
    if detail or creator:
        request_payload = request.model_dump() if hasattr(request, 'model_dump') else vars(request)
        if collection_recovery_protocol(dict(request_payload, collection_recovery_protocol=1)) != 1:
            raise RecoveryDeferred('ordinary_recovery_not_enabled')
    accounts = getattr(pipeline.crawler, 'account_store', None) or crawler_account_store
    if Path(accounts.db_path).resolve() != admission.account_db.resolve():
        raise RecoveryDeferred('ordinary_recovery_account_database_mismatch')
    requested = _requested_contract(request, start_page, max_total_notes, crawler_concurrency)
    if detail and requested != _requested_contract(SimpleNamespace(**payload), start_page,
            payload.get('max_total_notes'), payload.get('max_concurrency', 1)):
        raise ValueError('single-post admission and request contract disagree')
    if creator and requested != _requested_contract(SimpleNamespace(**payload), start_page,
            payload.get('max_total_notes'), crawler_concurrency):
        raise ValueError('creator admission and request contract disagree')


    try:
        # A durable contract owns settings and the initial authorized pool even
        # if the process dies between progress publication and ledger freeze.
        contract = runner.retry_check(lambda: OrdinaryRecoveryProgress.read_contract(
            progress_root, run_id, pipeline.job_id, health))
        bootstrap_wait_policy(runner, contract)
        schema_wait = install_recovery_schema(runner)
        state = recovery.snapshot()
        wait_policy = select_wait_policy(runner, state, contract)
        if contract is None:
            if state is not None:
                raise RecoveryDeferred('ordinary_frozen_contract_missing')
            mode = str(settings.triage_mode or 'off') if not (detail or creator) else None
            if not (detail or creator) and mode not in {'select', 'compare'}:
                raise RecoveryDeferred('ordinary_recovery_mode_not_enabled')
            eligible = []
            for account in accounts.available_accounts('dy'):
                try:
                    def validate():
                        with closing(admission.connect(timeout=.2)) as db:
                            admission.validate_user(db, row['owner_id'], account['id'])
                    runner.retry_check(validate)
                except AdmissionError as error:
                    if error.code == 'CRAWLER_ACCOUNT_FORBIDDEN':
                        continue
                    raise
                eligible.append(account['id'])
            if not eligible:
                raise RecoveryDeferred('ordinary_initial_eligible_pool_empty')
            retries = _startup_retries(pipeline.crawler.media_crawler_dir)
            if creator:
                requested.update(
                    page_limit=_crawler_default(pipeline.crawler.media_crawler_dir, 'DY_CREATOR_MAX_PAGES', 1),
                    no_progress_page_limit=_crawler_default(pipeline.crawler.media_crawler_dir, 'DY_CREATOR_MAX_NO_PROGRESS_PAGES', 1))
            plan = BudgetPlan(_work_units(requested), tuple(sorted(set(eligible))), retries)
            if detail or creator:
                contract = dict(requested, startup_retries=retries,
                    budget_plan=json.loads(json.dumps(asdict(plan))))
            else:
                comment_limit = int(getattr(request, 'max_comments', 0) or 0)
                contract = dict(requested, mode=mode,
                    candidate_count=max(int(settings.triage_candidates_per_keyword), requested['per_keyword']),
                    candidate_comments=min(int(settings.triage_candidate_comments), comment_limit) if requested['collect_comments'] else 0,
                    official_verify_patterns=list(settings.triage_official_verify_patterns),
                    startup_retries=retries, budget_plan=json.loads(json.dumps(asdict(plan))),
                    scoring_settings=dict(model=settings.triage_model, max_comments=settings.triage_candidate_comments,
                        request_timeout=settings.triage_request_timeout,
                        max_followers_personal_verified=settings.triage_max_followers_personal_verified,
                        max_followers_unverified=settings.triage_max_followers_unverified,
                        official_verify_patterns=list(settings.triage_official_verify_patterns),
                        rule_score_high=settings.triage_rule_score_high, rule_score_medium=settings.triage_rule_score_medium,
                        rule_score_low=settings.triage_rule_score_low, rule_score_cap=settings.triage_rule_score_cap))
        else:
            if any(contract.get(key) != value for key, value in requested.items()):
                raise ValueError('frozen ordinary business contract changed')
            if creator:
                for key in ('page_limit', 'no_progress_page_limit'):
                    if type(contract.get(key)) is not int or contract[key] < 1:
                        raise ValueError('invalid frozen creator page limit')
                    requested[key] = contract[key]
            raw_plan = dict(contract['budget_plan'])
            raw_plan['eligible_accounts'] = tuple(raw_plan['eligible_accounts'])
            plan = BudgetPlan(**raw_plan)
            expected_units = _work_units(requested)
            legacy_units = (expected_units if detail or creator else len(requested['terms']) + min(
                requested['max_total_notes'], len(requested['terms']) * requested['per_keyword']))
            # Never refill a frozen ledger on resume, including a contract
            # published before its ledger freeze. Equal legacy bounds remain
            # compatible; underbudget contracts require explicit reconciliation.
            if plan.work_units == legacy_units and legacy_units < expected_units:
                raise ValueError('frozen ordinary legacy budget undercounts detail work; reconciliation required')
            if (contract['startup_retries'] != plan.short_retry_limit
                    or plan.work_units != expected_units):
                raise ValueError('frozen ordinary budget contract mismatch')
        if state is None and wait_policy is not None:
            contract['wait_policy'] = wait_policy
        expected_plan = json.loads(json.dumps(asdict(plan)))
        if state is not None and state['plan'] != expected_plan:
            raise ValueError('ordinary ledger and business budget disagree')
        progress = OrdinaryRecoveryProgress(progress_root, run_id, pipeline.job_id, health, contract)
        namespace = hashlib.sha256(json.dumps([run_id, pipeline.job_id]).encode()).hexdigest()
        runner._write(recovery.freeze, 'ordinary-freeze-' + namespace, plan, initial_plan=plan,
            **({"wait_policy": wait_policy} if wait_policy is not None else {}))
        if schema_wait is not None:
            runner._write(recovery.finish_schema_wait, *schema_wait)
        runner._reconcile_busy_intents()
        runner._write(recovery.bind_work, 'ordinary-contract-' + namespace,
              work_id='ordinary-contract', descriptor={'contract': contract})
        runner.retry_check(check)
        runner.retry_check(health.checkpoint)
        pool = OnDemandAccountPool(accounts=accounts, cipher=auth_state_cipher, recovery=recovery,
            execution=execution, health=health, job_id=pipeline.job_id, preferred_id=preferred_id,
            ledger_write=runner._write, wait_event=runner.wait_event,
            wait_active=runner.wait_active, wait_pause=runner.wait_pause, retry_check=runner.retry_check)
        runner.pool = pool
        runner.probe_shared = runner.probe_shared_transport
        return runner, progress, contract
    except sqlite3.OperationalError as error:
        if (getattr(error, 'sqlite_errorcode', 0) & 255) != sqlite3.SQLITE_BUSY:
            raise
        raise RecoveryDeferred('ordinary_setup_database_busy') from error
    except OSError as error:
        raise RecoveryDeferred('ordinary_progress_reconciliation_required') from error
