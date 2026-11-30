"""Claim-local monotonic WAIT accounting; never durable launch authority."""
from contextlib import contextmanager
import math
from pathlib import Path
import sqlite3
import threading
import time


WAIT_POLICY = 'claim_local_v1'
WAIT_LIMIT_MS = 3_600_000


class RecoveryWaitExhausted(RuntimeError):
    reason = 'wait_budget_exhausted'

    def __init__(self):
        super().__init__(self.reason)


class RecoveryWaitActive(RuntimeError):
    reason = 'reconcile_active_wait'

    def __init__(self):
        super().__init__(self.reason)


class CollectionWaitController:
    def __init__(self, health, db_path, run_id, claim_token, *, limit_ms=WAIT_LIMIT_MS,
                 monotonic=None, sleep=None):
        if type(limit_ms) is not int or not 0 < limit_ms <= WAIT_LIMIT_MS:
            raise ValueError('bounded positive wait limit required')
        self.health = health
        self.identity = (str(Path(db_path).resolve()), run_id, claim_token)
        if not run_id or not claim_token:
            raise ValueError('claim identity required')
        if ((getattr(health, 'run_id', run_id), getattr(health, 'claim_token', claim_token))
                != (run_id, claim_token)):
            raise ValueError('wait controller health identity mismatch')
        health_db = getattr(getattr(health, 'store', None), 'db_path', None)
        if health_db is not None and str(Path(health_db).resolve()) != self.identity[0]:
            raise ValueError('wait controller health database mismatch')
        self.limit_ms = limit_ms
        self._clock = monotonic or time.monotonic
        self._sleep = sleep or time.sleep
        self._lock = threading.Lock()
        self._used_seconds = 0.0
        self._last = self._clock()
        self._scopes = set()

    def _sample(self):
        now = self._clock()
        if self._scopes:
            self._used_seconds += max(0, now - self._last)
        self._last = now
        return min(self.limit_ms, int(round(self._used_seconds * 1000)))

    @property
    def used_ms(self):
        with self._lock:
            return self._sample()

    @property
    def remaining_ms(self):
        return max(0, self.limit_ms - self.used_ms)

    @property
    def active(self):
        with self._lock:
            return bool(self._scopes)

    def check(self):
        self.health.check()
        if self.remaining_ms <= 0:
            raise RecoveryWaitExhausted()

    def ensure_idle(self):
        self.check()
        if self.active:
            raise RecoveryWaitActive()

    def event(self, event, reason):
        if event not in {'begin', 'checkpoint', 'end'} or not reason:
            raise ValueError('WAIT event and reason required')
        with self._lock:
            used = self._sample()
            if event == 'begin' and used < self.limit_ms:
                self._scopes.add('resource_wait')
            elif event == 'end':
                self._scopes.discard('resource_wait')
            return dict(waited_ms=used, remaining_ms=self.limit_ms - used,
                        deferred=used >= self.limit_ms, active=bool(self._scopes))

    @contextmanager
    def scope(self, reason):
        token = (reason, object())
        self.check()
        with self._lock:
            self._sample()
            self._scopes.add(token)
        try:
            yield self
        finally:
            with self._lock:
                self._sample()
                self._scopes.discard(token)

    wait = scope

    def pause(self, seconds, reason='sqlite_busy'):
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError('finite nonnegative pause required')
        with self.scope(reason):
            end = self._clock() + seconds
            while True:
                self.check()
                remaining = end - self._clock()
                if remaining <= 0:
                    return
                # No controller lock is held while checking authority or sleeping.
                self._sleep(min(.05, remaining, self.remaining_ms / 1000))

    @staticmethod
    def retryable_read(error):
        code = getattr(error, 'sqlite_errorcode', None)
        return (isinstance(error, sqlite3.OperationalError) and type(code) is int
                and (code & 255) == sqlite3.SQLITE_BUSY
                and any(getattr(error, marker, False) for marker in (
                    'recovery_snapshot_read_closed', 'execution_claim_read_closed')))

    def read_retry(self, call, *args, reason='sqlite_busy', **kwargs):
        # The first uncontended READ is not WAIT. After BUSY, include retry
        # queries in the same span, ending before the caller resumes collection.
        self.check()
        try:
            result = call(*args, **kwargs)
            self.check()
            return result
        except sqlite3.Error as error:
            if not self.retryable_read(error):
                raise
        with self.scope(reason):
            while True:
                self.pause(.01, reason)
                self.check()
                try:
                    result = call(*args, **kwargs)
                except sqlite3.Error as error:
                    if not self.retryable_read(error):
                        raise
                else:
                    self.check()
                    return result


_binding_lock = threading.Lock()


def get_collection_wait_controller(health, db_path, run_id, claim_token, **kwargs):
    identity = (str(Path(db_path).resolve()), run_id, claim_token)
    with _binding_lock:
        controller = getattr(health, 'collection_wait_controller', None)
        if controller is None:
            controller = CollectionWaitController(health, db_path, run_id, claim_token, **kwargs)
            health.collection_wait_controller = controller
        elif controller.identity != identity or controller.health is not health:
            raise ValueError('wait controller cannot change claim identity')
        return controller


def bind_on_health(health, *, db_path, run_id, claim_token, **kwargs):
    return get_collection_wait_controller(health, db_path, run_id, claim_token, **kwargs)
