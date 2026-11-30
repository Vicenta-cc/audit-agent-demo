"""Public recovery evidence: pure projection and explicitly read-only durable loader."""
from .collection_recovery import read_needs_recovery, read_is_success, verification_recorded, effective_disposition
from copy import deepcopy
import hashlib
import json

REASONS = frozenset('execution_not_valid platform_verification_required fixed_exit_not_valid outcome_unknown committed_receipt_missing database_busy old_operation_pending request_budget_exhausted shared_resource_cooldown account_authorization_changed insufficient_failure_evidence safety_checks_pending authentication_settlement_pending execution_budget_exhausted account_switch_policy_pending eligible_pool_unavailable bound_account_busy unknown_scope_diagnostic_accounts_exhausted fault_scope_unconfirmed wait_budget_exhausted wait_clock_regressed pending_attempt active_wait other'.split())
CONTINUITY_REASONS = frozenset({'cursor_compatibility_unverified', 'cursor_rejected', 'unfinished_item_retired', 'empty_result_restart'})
COUNTS = ('launches', 'local_retries', 'auth_failures', 'wait_used_ms', 'busy_scans',
          'account_switches', 'recovered_work_count', 'pending_attempts')


def _count(value):
    if type(value) is not int or not 0 <= value <= 2**63 - 1:
        raise ValueError('invalid recovery summary count')
    return value


def validate_recovery_summary(value):
    fields = {'version', *COUNTS, 'stop_reasons', 'pending_reasons', 'continuity'}
    local = isinstance(value, dict) and value.get('version') == 2
    if local:
        fields |= {'wait_accounting'}
    if (not isinstance(value, dict) or set(value) != fields
            or type(value['version']) is not int or value['version'] not in (1, 2)):
        raise ValueError('invalid recovery summary version or fields')
    if local and value['wait_accounting'] != {
            'policy': 'claim_local_v1', 'scope': 'execution_claim',
            'wait_used_ms_scope': 'legacy_ledger_only', 'cross_claim_elapsed_available': False}:
        raise ValueError('invalid local wait accounting disclosure')
    for key in COUNTS:
        _count(value[key])
    for key in ('stop_reasons', 'pending_reasons'):
        reasons = value[key]
        if (not isinstance(reasons, list) or any(type(r) is not str or r not in REASONS for r in reasons)
                or reasons != sorted(set(reasons))):
            raise ValueError('invalid recovery summary reasons')
    continuity = value['continuity']
    if not isinstance(continuity, dict) or set(continuity) != {'degraded_sessions', 'reasons'}:
        raise ValueError('invalid recovery continuity summary')
    _count(continuity['degraded_sessions'])
    reasons = continuity['reasons']
    if (not isinstance(reasons, list) or any(type(r) is not str or r not in CONTINUITY_REASONS for r in reasons)
            or reasons != sorted(set(reasons)) or bool(reasons) != bool(continuity['degraded_sessions'])):
        raise ValueError('invalid recovery continuity reasons')
    if (value['pending_attempts'] > value['launches'] or value['recovered_work_count'] > value['launches']
            or value['account_switches'] > max(0, value['launches'] - 1)):
        raise ValueError('inconsistent recovery summary counts')
    return deepcopy(value)


def summarize_recovery(state, geographic=None):
    """Use sequence, never token/JSON ordering; retain no identities or paths."""
    if not isinstance(state, dict) or state.get('plan', {}).get('protocol_version') != 1:
        raise ValueError('unsupported durable recovery state')
    policy = state.get('wait_policy')
    if policy not in (None, 'claim_local_v1'):
        raise ValueError('unsupported recovery wait policy')
    result = {'version': 2 if policy else 1, **{key: _count(state[key]) for key in COUNTS[:5]}}
    if policy:
        result['wait_accounting'] = {
            'policy': policy, 'scope': 'execution_claim',
            'wait_used_ms_scope': 'legacy_ledger_only', 'cross_claim_elapsed_available': False}
    attempts = list(state['attempts'].values())
    sequences = [a.get('sequence') for a in attempts]
    if (any(type(n) is not int for n in sequences)
            or sorted(sequences) != list(range(1, result['launches'] + 1))):
        raise ValueError('untrustworthy recovery attempt sequence')
    attempts.sort(key=lambda a: a['sequence'])
    switches = sum(a['account_id'] != b['account_id'] for a, b in zip(attempts, attempts[1:]))
    failed, recovered, pending, stops, waits = set(), set(), 0, set(), set()
    for attempt_id, attempt in sorted(state['attempts'].items(), key=lambda pair: pair[1]['sequence']):
        work = attempt.get('work_id')
        receipt = attempt.get('read_result', {}).get('receipt', {})
        # Global hard stops can precede disposition persistence. Terminal typed
        # receipts remain authoritative even when cleanup is still pending.
        stop_reason = {'verification': 'platform_verification_required',
                       'exit_changed': 'fixed_exit_not_valid',
                       'cancelled': 'execution_not_valid',
                       'execution_lost': 'execution_not_valid'}.get(receipt.get('kind'))
        if receipt.get('kind') == 'verification' and verification_recorded(state, attempt_id):
            stop_reason = None
        if receipt.get('status') == 'failed' and stop_reason:
            stops.add(stop_reason)
        if attempt['status'] != 'settled':
            pending += 1
        if read_needs_recovery(attempt) or attempt.get('outcome') in {'unknown', 'rolled_back'}:
            if work:
                failed.add(work)
        elif read_is_success(attempt) and attempt['status'] == 'settled' and work in failed:
            recovered.add(work)
        disposition = effective_disposition(attempt)
        reason = disposition.get('reason')
        reason = reason if reason in REASONS else 'other'
        if disposition.get('action') == 'stop_or_defer':
            stops.add(reason)
        # A durable resolution closes the disposition; history alone is not pending.
        if disposition.get('action') == 'wait_and_resume':
            waits.add(reason)
    # Untyped verification may have no READ receipt. Its dedicated notification
    # begin receipt proves the stop, not that the callback completed. Bind all
    # persisted identities rather than searching exception text or token prefixes.
    for attempt_id, attempt in state['attempts'].items():
        begin = hashlib.sha256(json.dumps(('verification-notify', attempt_id, 'begin'),
            ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
        expected = dict(progress_id=begin, incident_id='verification-notify:' + attempt_id,
                        evidence_ref=json.dumps({'attempt_id': attempt_id, 'account_id': attempt['account_id']},
                                                sort_keys=True, separators=(',', ':')))
        if (state.get('progress_ids', {}).get(begin) == expected
                and not verification_recorded(state, attempt_id)):
            stops.add('platform_verification_required')
    if pending:
        waits.add('pending_attempt')
    if state.get('active_wait') is not None:
        waits.add('active_wait')
    if state.get('wait_clock_regressed'):
        waits.add('wait_clock_regressed')
    if state['wait_used_ms'] >= state['plan'].get('wait_limit_ms', 3_600_000):
        stops.add('wait_budget_exhausted')
    sessions, reasons = set(), set()
    for query in (geographic or {}).get('queries', {}).values():
        continuation = (query.get('capture') or {}).get('continuation') or {}
        continuity = continuation.get('continuity') or {}
        if continuity.get('mode') != 'restart_degraded':
            continue
        reason, session = continuity.get('reason'), continuation.get('session_id')
        if reason not in CONTINUITY_REASONS or not isinstance(session, str) or not session:
            raise ValueError('invalid durable geographic continuity')
        sessions.add(session)
        reasons.add(reason)
    result.update(account_switches=switches, recovered_work_count=len(recovered), pending_attempts=pending,
                  stop_reasons=sorted(stops), pending_reasons=sorted(waits),
                  continuity={'degraded_sessions': len(sessions), 'reasons': sorted(reasons)})
    return validate_recovery_summary(result)


def recovery_completeness(summaries):
    """Structured Chinese disclosure generated without a model/provider call."""
    values = [validate_recovery_summary(s) for s in summaries]
    degraded = sum(s['continuity']['degraded_sessions'] for s in values)
    pending = any(s['pending_reasons'] for s in values)
    stopped = any(s['stop_reasons'] for s in values)
    paragraphs = [f"采集过程中实际换号 {sum(s['account_switches'] for s in values)} 次，失败后恢复成功的采集操作 {sum(s['recovered_work_count'] for s in values)} 项。"]
    if any(s['version'] == 2 for s in values):
        paragraphs.append('新等待协议在同一执行认领内累计本地单调时钟等待；进程或认领变化后不提供跨认领精确秒数。wait_used_ms 仅表示保留的旧账本等待，不表示本地等待为零。')
    if any(s['version'] == 1 for s in values):
        paragraphs.append('旧记录继续使用持久化等待账本及原有待核对状态。')
    if degraded:
        paragraphs.append(f"有 {degraded} 个分页会话已降级为当前关键词重新搜索并去重，可能重复或漏采，不能视为完整连续分页。")
    else:
        paragraphs.append('恢复记录未标记分页连续性降级；这不代表平台数据已完整采集。')
    if pending:
        paragraphs.append('仍有采集操作或等待状态待核对，未确认结果不计为恢复成功。')
    if stopped:
        paragraphs.append('采集记录包含中止或预算耗尽决定，报告仅覆盖已确认成果。')
    return {'status': 'degraded' if degraded else 'recorded', 'pending': pending,
            'stopped': stopped, 'paragraphs': paragraphs}


def _summary_busy_intents(root, run_id, journal_type=None):
    """A missing legacy directory is empty; malformed evidence is never empty."""
    from pathlib import Path
    from .collection_busy_intent import BusyIntentJournal, BusyIntentInvalid
    root = Path(root)
    if not root.is_absolute() or root.resolve() != root or root.is_symlink():
        raise BusyIntentInvalid('noncanonical BUSY evidence root')
    try:
        root.lstat()
    except FileNotFoundError:
        return []
    return (journal_type or BusyIntentJournal)(root, run_id).read_all()


def _check_summary_busy_receipts(recovery, intents):
    from .collection_busy_intent import BusyIntentInvalid
    for intent in intents:
        receipt = recovery._receipt(intent['event_token'],
            recovery.fingerprint('busy_wait', intent))
        if (not isinstance(receipt, dict)
                or receipt.get('busy_event_token') != intent['event_token']
                or type(receipt.get('busy_accounting_conservative')) is not bool
                or type(receipt.get('busy_charged_ms')) is not int
                or not 0 < receipt['busy_charged_ms'] <= intent['upper_bound_ms']
                or (receipt['busy_accounting_conservative']
                    and receipt['busy_charged_ms'] != intent['upper_bound_ms'])):
            raise BusyIntentInvalid('BUSY accounting receipt unconfirmed')


def read_recovery_summary(recovery, job_store, *, binding=None, geographic=None, check,
                          health=None, validate_state=None, busy_root=None):
    """Read existing evidence only; never create a collector, lease or receipt."""
    # Bypass runner read recovery: report projection must never debit or write.
    from contextlib import closing
    import sqlite3
    from .collection_recovery_runner import RecoveryDeferred
    from .geographic_execution_store import GeographicExecutionStore
    from .collection_busy_intent import BusyIntentInvalid
    from .collection_unknown_intent import UnknownIntentJournal, UnknownIntentInvalid
    from .collection_wait import RecoveryWaitExhausted
    try:
        check()
        intents = []
        unknowns = []
        if busy_root is not None:
            intents = _summary_busy_intents(busy_root, recovery.run_id)
            # Read receipts before state so an acknowledged debit is visible
            # to the subsequent snapshot, never the reverse order.
            _check_summary_busy_receipts(recovery, intents)
            unknowns = _summary_busy_intents(busy_root, recovery.run_id, UnknownIntentJournal)
            for intent in unknowns:
                if recovery._receipt(intent['operation_token'], intent['payload_hash']) is None:
                    raise UnknownIntentInvalid('original mutation receipt unconfirmed')
        # This budget belongs only to pure summary reads, never business READs
        # or mutations. The store proves the failed connection was closed.
        if health is None:
            state = recovery._snapshot()
        else:
            import time
            deadline = min(time.monotonic() + .2, health.deadline)
            from contextlib import ExitStack
            with ExitStack() as stack:
                last_busy = None
                local_wait = (getattr(health, "collection_wait_controller", None)
                              if getattr(health, "collection_wait_enabled", True) else None)
                wait_scope = None
                while True:
                    health.check()
                    if last_busy is not None and time.monotonic() >= deadline:
                        raise last_busy
                    try:
                        state = recovery._snapshot()
                        break
                    except sqlite3.OperationalError as error:
                        code = getattr(error, 'sqlite_errorcode', None)
                        if (type(code) is not int or (code & 255) != sqlite3.SQLITE_BUSY
                                or not getattr(error, 'recovery_snapshot_read_closed', False)):
                            raise
                        health.check()
                        if local_wait is not None and wait_scope is None:
                            wait_scope = stack.enter_context(local_wait.scope("summary_database"))
                        last_busy = error
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise
                        if local_wait is not None:
                            local_wait.pause(min(.01, remaining))
                        else:
                            time.sleep(min(.01, remaining))
            health.checkpoint_once(timeout=max(0, deadline - time.monotonic()))
        if validate_state is not None:
            try:
                validate_state(state)
            except (KeyError, TypeError, ValueError) as error:
                raise RecoveryDeferred('recovery_summary_reconciliation_required') from error
        if binding is not None and geographic is None:
            contract = state['works']['geographic-contract']['descriptor']['contract']
            expected = dict(owner=binding['owner'], session=binding['session_id'],
                draft=binding['draft_id'], revision=binding['revision'],
                run_id=binding['run_id'], job_id=binding['job_id'],
                config_hash=binding['config_hash'], p2_plan_digest=binding['p2_digest'])
            def read(snapshot):
                plan = snapshot['plan']
                if plan['binding'] | plan['runtime_binding'] != expected:
                    raise ValueError('geographic recovery summary identity mismatch')
                return {'queries': {key: {'capture': {'continuation':
                    (query.get('capture') or {}).get('continuation', {})}}
                    for key, query in snapshot['queries'].items()}}
            with closing(job_store._connect()) as db:
                db.execute('BEGIN')
                geographic = GeographicExecutionStore.read_connection(db,
                    contract['geographic_execution_id'], contract['plan_digest'], read)
        summary = summarize_recovery(state, geographic)
        if busy_root is not None and _summary_busy_intents(busy_root, recovery.run_id) != intents:
            raise BusyIntentInvalid('BUSY evidence changed during summary')
        if busy_root is not None and _summary_busy_intents(
                busy_root, recovery.run_id, UnknownIntentJournal) != unknowns:
            raise UnknownIntentInvalid('unknown mutation evidence changed during summary')
        check()
        return summary
    except RecoveryWaitExhausted as error:
        raise RecoveryDeferred('wait_budget_exhausted') from error
    except (OSError, BusyIntentInvalid, UnknownIntentInvalid) as error:
        raise RecoveryDeferred('recovery_summary_reconciliation_required') from error
    except (KeyError, TypeError, ValueError, sqlite3.Error) as error:
        reason = 'geographic_summary_reconciliation_required' if binding is not None else 'recovery_summary_reconciliation_required'
        raise RecoveryDeferred(reason) from error
