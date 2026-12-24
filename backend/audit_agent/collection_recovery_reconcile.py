"""Offline reconciliation of original READs; never launches replacement work."""
import hashlib
import json
import os
import stat
from pathlib import Path

from backend.task_admission.resources import _held, account_lock_path, file_lease
from .crawler_read_operation import ReadIdentity, read_terminal_receipt, validate_terminal_receipt
from .crawler_route import assert_fresh_account_stopped, reconcile_stopped_route_admissions
from .collection_recovery import read_output_metadata


def _artifact(runner, attempt_id, attempt):
    from .collection_recovery_runner import RecoveryDeferred
    directory = runner.root / attempt_id
    if directory.parent != runner.root or directory.resolve() != directory:
        raise RecoveryDeferred('output_path_mismatch')
    identity = ReadIdentity(attempt['account_operation_token'], attempt['account_id'],
                            attempt['phase'], attempt_id, attempt['payload_hash'])
    persisted = attempt.get('read_result')
    receipt = (validate_terminal_receipt(json.dumps(persisted['receipt']), identity)
               if persisted is not None else read_terminal_receipt(directory / 'terminal.json', identity))
    if receipt['kind'] == 'startup_rejected':
        # Raw child evidence alone cannot replace the original parent's latch.
        # Only an already accepted immutable ledger result survives a restart.
        proof = receipt['startup_rejection']
        if (persisted is None or proof['route']['operation_id'] != attempt['route_id']
                or proof['execution']['run_id'] != runner.recovery.run_id):
            raise RecoveryDeferred('startup_rejection_unconfirmed')
    if receipt['effect'] != 'read' or receipt['kind'] in {'unknown', 'unknown_result', 'sqlite_busy'}:
        raise RecoveryDeferred('read_result_unknown')
    path = directory / 'result.json'
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError('result is not a regular file')
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            data = stream.read()
    finally:
        os.close(fd)
    envelope = json.loads(data)
    for key, value in dict(work_id=attempt['work_id'], payload_hash=attempt['payload_hash'],
                           account_id=attempt['account_id'], attempt_id=attempt_id,
                           route_id=attempt['route_id']).items():
        if envelope.get(key) != value:
            raise ValueError('result identity mismatch')
    if envelope.get('delivery_pending') is not False:
        raise RecoveryDeferred('delivery_pending_original_account')
    if (not isinstance(envelope.get('exit_id'), str) or not envelope['exit_id']
            or type(envelope.get('exit_generation')) is not int or envelope['exit_generation'] < 0):
        raise ValueError('exit provenance missing')
    if receipt['status'] == 'success':
        from .crawler_adapter import CrawlOutput
        output = dict(envelope['output'])
        output['output_dir'] = Path(output['output_dir'])
        CrawlOutput(**output)
    result = dict(receipt=receipt, output_ref=str(path), output_sha256=hashlib.sha256(data).hexdigest())
    recorded = {**result, **read_output_metadata(receipt, envelope)}
    if attempt.get('read_result') is not None and attempt['read_result'] != recorded:
        raise ValueError('persisted result hash/receipt mismatch')
    return result


def reconcile_pending(runner):
    """Return proven original attempts for the runner's idempotent Run settlement.

    Account-only revocation does not forbid maintenance. Current task authority,
    real exclusive FD, original generations and stopped resources remain required.
    A terminal without the parent's result envelope cannot settle an operation.
    """
    from .collection_recovery_runner import RecoveryDeferred, _key
    from .account_operation_store import AccountOperationStore
    proven = []
    runner.check()
    state = runner.recovery.snapshot()
    if state is None:
        raise RecoveryDeferred('recovery_budget_not_frozen')
    for attempt_id, attempt in runner._ordered(state):
        if attempt['status'] == 'settled':
            continue
        try:
            runner.check()
            result = _artifact(runner, attempt_id, attempt)
            if result['receipt']['kind'] == 'verification':
                from .collection_recovery import verification_notification, verification_isolation
                if not verification_notification(state, attempt_id):
                    raise RecoveryDeferred('verification_delivery_pending')
                if not verification_isolation(state, attempt_id):
                    # Legacy completed notifications can prove current isolation;
                    # no callback is replayed and the original owner is still checked below.
                    runner._verification_stop(attempt_id, attempt['account_id'])
                    state = runner.recovery.snapshot()
                if not verification_isolation(state, attempt_id):
                    raise RecoveryDeferred('verification_delivery_pending')
            accounts = runner.pool.accounts
            row = runner.pool._check()
            token = attempt['account_operation_token']
            original = accounts.get_account_operation(token, timeout=.05)
            if (original is None or original['account_id'] != attempt['account_id']
                    or original['job_id'] != runner.pool.job_id or original['owner_id'] != row['owner_id']
                    or not original['begin_nonce']
                    or json.dumps([original['expected_auth_revision'], original['profile_generation']],
                                  separators=(',', ':'), ensure_ascii=False) != attempt['auth_generation']):
                raise RecoveryDeferred('account_operation_identity_mismatch')
            path = account_lock_path('dy', attempt['account_id']).resolve()
            held = next((handle for key, handle in _held.get() if key == path and not handle.closed), None)
            # Existing Scheduler ownership permits maintenance only after every
            # Route ended. Fresh takeover additionally recovers stopped admissions.
            with file_lease(path, reentrant=held is not None) as acquired:
                if not acquired:
                    raise RecoveryDeferred('original_account_still_owned')
                handle = held or next(handle for key, handle in _held.get() if key == path)
                runner.check()
                if held is not None:
                    assert_fresh_account_stopped(attempt['account_id'], timeout=.05)
                else:
                    assert_fresh_account_stopped(attempt['account_id'], recover_stopped=True, timeout=.05)
                    reconcile_stopped_route_admissions(accounts, attempt['account_id'], handle)
                if _artifact(runner, attempt_id, attempt) != result:
                    raise RecoveryDeferred('original_artifact_changed_during_takeover')
                receipt = result['receipt']
                outcome = ('auth_failed' if receipt['kind'] == 'auth_invalid' else
                           'completed' if receipt['status'] == 'success' else 'non_auth_error')
                if outcome == 'auth_failed' and (receipt['scope'] != 'account' or receipt['code'] != 'ACCOUNT_AUTH_INVALID'):
                    raise ValueError('invalid authentication proof')
                runner.check()
                AccountOperationStore(accounts).settle(token, outcome=outcome,
                    message=receipt['code'] if outcome == 'auth_failed' else '',
                    begin_nonce=original['begin_nonce'], timeout=.05)
                runner.check()
                runner._write(runner.recovery.record_read_result, _key('result', attempt_id),
                              attempt_id, **result)
            proven.append((attempt_id, runner.recovery.snapshot()['attempts'][attempt_id]))
        except RecoveryDeferred:
            raise
        except Exception as error:
            raise RecoveryDeferred('original_read_reconciliation_required') from error
    return proven
