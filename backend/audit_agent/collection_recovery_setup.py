"""Schema wait accounting before a collection ledger has been frozen."""
import math
import time
from uuid import uuid4

from .collection_busy_intent import WAIT_CAP_MS, make_intent


def install_recovery_schema(runner):
    """Persist accounting evidence before waiting; never grant collection rights."""
    from .collection_recovery_store import CollectionRecoveryStore
    if getattr(runner, 'local_wait', None) is not None:
        waiting = False
        def before_local_wait():
            nonlocal waiting
            waiting = True
            result = runner.wait_event('begin', 'schema_install')
            return min(runner.health.deadline, time.monotonic() + result['remaining_ms'] / 1000)
        try:
            CollectionRecoveryStore.install(runner.recovery.db_path, check=runner.check,
                deadline=runner.health.deadline, before_wait=before_local_wait)
        finally:
            if waiting:
                runner.wait_event('end', 'schema_install')
        return None
    intent = None
    started = None
    deadline = runner.health.deadline

    def before_wait():
        nonlocal intent, started
        if intent is None:
            from .collection_recovery_runner import RecoveryDeferred
            recovery = runner.recovery
            remaining = recovery.remaining_wait_ms(runner.busy_intents.read_all(), WAIT_CAP_MS,
                                                    now_ms=runner.clock_ms())
            if remaining <= 0:
                raise RecoveryDeferred('wait_budget_exhausted')
            started = time.monotonic()
            bound = max(1, min(remaining, math.ceil((deadline - started) * 1000)))
            intent = make_intent(recovery.run_id, recovery.claim_token,
                'schema-install:' + uuid4().hex,
                recovery.fingerprint('schema_install', {}),
                'busy-wait:' + uuid4().hex, bound)
            runner.busy_intents.persist(intent)
        return started + intent['upper_bound_ms'] / 1000

    CollectionRecoveryStore.install(runner.recovery.db_path, check=runner.check,
        deadline=deadline, before_wait=before_wait)

    return (intent, max(1, math.ceil((time.monotonic() - started) * 1000))) if intent else None


def select_wait_policy(runner, state, contract=None):
    """Existing evidence selects its protocol; never migrate a frozen ledger."""
    from .collection_recovery_runner import RecoveryDeferred
    local = 'claim_local_v1'
    old_busy = bool(runner.busy_intents.read_all())
    policy = (state.get('wait_policy') if state is not None else
              contract.get('wait_policy') if contract is not None else
              None if old_busy else local)
    if policy not in (None, local):
        raise RecoveryDeferred('recovery_wait_policy_unrecognized')
    if state is not None and contract is not None and contract.get('wait_policy') != policy:
        raise RecoveryDeferred('recovery_wait_policy_mismatch')
    if policy == local and old_busy:
        raise RecoveryDeferred('recovery_wait_policy_legacy_evidence')
    runner.activate_wait_policy(policy)
    return policy


def bootstrap_wait_policy(runner, contract=None):
    # Before schema/snapshot reads establish the stored protocol, only closed
    # reads/schema setup may use the provisional controller. No READ is granted.
    return select_wait_policy(runner, None, contract)
