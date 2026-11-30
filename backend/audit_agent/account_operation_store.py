"""Short account-DB transactions protecting unresolved collection outcomes.

These records do not grant authorization or a Route lease. Callers first hold
an actual account FD, and retain it until a known outcome is committed. A pending
record survives owner death; browser drain alone must never resolve it.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime
from pathlib import Path
import sqlite3
import json


TERMINAL_OUTCOMES = frozenset({'completed', 'auth_failed', 'cancelled', 'non_auth_error'})


class AccountOperationPending(RuntimeError):
    code = 'ACCOUNT_OPERATION_PENDING'

    def __init__(self):
        super().__init__(self.code)


class AccountOperationConflict(RuntimeError):
    code = 'ACCOUNT_OPERATION_CONFLICT'

    def __init__(self):
        super().__init__(self.code)


def ensure_account_operation_schema(connection):
    owns_transaction = not connection.in_transaction
    if owns_transaction:
        connection.execute('BEGIN IMMEDIATE')
    try:
        # Additive and idempotent; never convert existing account states or discard
        # pending records. Old binaries may not share a runtime with this protocol.
        connection.execute('''CREATE TABLE IF NOT EXISTS crawler_account_operations (
            operation_token TEXT PRIMARY KEY,
            begin_nonce TEXT NOT NULL DEFAULT '',
            account_id TEXT NOT NULL,
            job_id TEXT NOT NULL,
            owner_id TEXT NOT NULL,
            expected_auth_revision INTEGER NOT NULL,
            profile_generation TEXT NOT NULL,
            state TEXT NOT NULL CHECK (state IN
                ('pending','completed','auth_failed','cancelled','non_auth_error','recovered')),
            result_auth_revision INTEGER,
            recovery_operation_id TEXT NOT NULL DEFAULT '',
            error_code TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            resolved_at TEXT NOT NULL DEFAULT ''
        )''')
        columns = {row[1] for row in connection.execute('PRAGMA table_info(crawler_account_operations)')}
        if 'begin_nonce' not in columns:
            connection.execute("ALTER TABLE crawler_account_operations ADD COLUMN begin_nonce TEXT NOT NULL DEFAULT ''")
        connection.execute('''CREATE UNIQUE INDEX IF NOT EXISTS idx_account_operation_pending
            ON crawler_account_operations(account_id) WHERE state='pending' ''')
        connection.execute('''CREATE TABLE IF NOT EXISTS crawler_account_auth_recoveries (
            login_operation_id TEXT PRIMARY KEY, account_id TEXT NOT NULL,
            pending_tokens TEXT NOT NULL, stopped_at TEXT NOT NULL)''')
        connection.execute('''CREATE INDEX IF NOT EXISTS idx_account_operation_account
            ON crawler_account_operations(account_id, created_at)''')
        if owns_transaction:
            connection.commit()
    except BaseException:
        if owns_transaction:
            connection.rollback()
        raise


def _now():
    return datetime.now().isoformat(timespec='microseconds')


def _record(row):
    return dict(row) if row is not None else None


def _get(connection, token):
    return _record(connection.execute(
        'SELECT * FROM crawler_account_operations WHERE operation_token=?', (token,)).fetchone())


def _pending(connection, account_id):
    return [dict(row) for row in connection.execute(
        "SELECT * FROM crawler_account_operations WHERE account_id=? AND state='pending'",
        (account_id,))]


def _guard(connection, account_id, allowed_token):
    if any(row['operation_token'] != allowed_token for row in _pending(connection, account_id)):
        raise AccountOperationPending()


def guard_account_operations(db_path, account_id, *, allowed_token=None, timeout=.05):
    """Read-only fresh-claim guard; never initialize/migrate a database here.

    An absent table is an unmigrated database with no protocol records. Missing
    or unreadable databases propagate an error; callers must remain fail closed.
    """
    uri = Path(db_path).expanduser().resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=timeout)) as connection:
        connection.row_factory = sqlite3.Row
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='crawler_account_operations'"
        ).fetchone()
        if exists:
            _guard(connection, account_id, allowed_token)


class AccountOperationStore:
    def __init__(self, accounts):
        self.accounts = accounts

    def get(self, token, *, connection=None, timeout=.05):
        if connection is not None:
            return _get(connection, token)
        with closing(self.accounts._connect(timeout=timeout)) as conn, conn:
            return _get(conn, token)

    def pending(self, account_id, *, connection=None, timeout=.05):
        if connection is not None:
            return _pending(connection, account_id)
        with closing(self.accounts._connect(timeout=timeout)) as conn, conn:
            return _pending(conn, account_id)

    def pending_for_job(self, job_id, owner_id, *, timeout=.05):
        """Read-only crash-gap check; never grants task/account authority."""
        if not job_id or not owner_id:
            raise ValueError('ACCOUNT_OPERATION_IDENTITY_REQUIRED')
        with closing(self.accounts._connect(timeout=timeout)) as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM crawler_account_operations WHERE job_id=? AND owner_id=? AND state='pending' ORDER BY created_at, operation_token",
                (job_id, owner_id))]

    def guard(self, account_id, *, allowed_token=None, connection=None, timeout=.05):
        if connection is not None:
            return _guard(connection, account_id, allowed_token)
        with closing(self.accounts._connect(timeout=timeout)) as conn, conn:
            return _guard(conn, account_id, allowed_token)

    @staticmethod
    def _same_generation(account, operation):
        return bool(account and account['platform'] == 'dy'
                    and account['auth_state_revision'] == operation['expected_auth_revision']
                    and str(account.get('profile_generation') or '') == operation['profile_generation'])

    def begin(self, account_id, operation_token, *, job_id, owner_id,
              expected_auth_revision=None, profile_generation=None, begin_nonce=None, timeout=.05):
        if not all(isinstance(value, str) and value for value in
                   (account_id, operation_token, job_id, owner_id)):
            raise ValueError('ACCOUNT_OPERATION_IDENTITY_REQUIRED')
        # No store mutex: SQLite serializes these short CAS transactions. This
        # avoids waiting behind a different account's long store operation.
        with closing(self.accounts._connect(timeout=timeout)) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            account = self.accounts.get(account_id, connection=conn)
            if not account or account['platform'] != 'dy' or account['status'] != 'active':
                raise AccountOperationConflict()
            revision = account['auth_state_revision']
            generation = str(account.get('profile_generation') or '')
            if (expected_auth_revision is not None and expected_auth_revision != revision
                    or profile_generation is not None and profile_generation != generation):
                raise AccountOperationConflict()
            old = _get(conn, operation_token)
            if old is not None:
                if (old['account_id'] != account_id or old['job_id'] != job_id
                        or old['owner_id'] != owner_id or old['state'] != 'pending'
                        or begin_nonce is not None and old['begin_nonce'] != begin_nonce
                        or not self._same_generation(account, old)):
                    raise AccountOperationConflict()
                return old
            _guard(conn, account_id, None)
            conn.execute('''INSERT INTO crawler_account_operations
                (operation_token,account_id,job_id,owner_id,expected_auth_revision,
                 profile_generation,begin_nonce,state,created_at) VALUES (?,?,?,?,?,?,?,'pending',?)''',
                (operation_token, account_id, job_id, owner_id, revision, generation, begin_nonce or '', _now()))
            return _get(conn, operation_token)

    def settle(self, token, *, outcome, message='', begin_nonce=None, timeout=.05):
        if outcome not in TERMINAL_OUTCOMES:
            raise ValueError('ACCOUNT_OPERATION_OUTCOME_INVALID')
        with closing(self.accounts._connect(timeout=timeout)) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            operation = _get(conn, token)
            if operation is None or (begin_nonce is not None and operation['begin_nonce'] != begin_nonce):
                raise AccountOperationConflict()
            if operation['state'] != 'pending':
                if operation['state'] == outcome and operation['error_code'] == ('AUTHENTICATION_FAILED' if outcome == 'auth_failed' else ''):
                    return operation  # Idempotent read-back of a confirmed result.
                raise AccountOperationConflict()
            account = self.accounts.get(operation['account_id'], connection=conn)
            if not self._same_generation(account, operation):
                raise AccountOperationConflict()
            if outcome == 'auth_failed':
                # Preserve disabled/risk state rather than treating a concurrent
                # challenge as a plain login expiry. No browser/Route work here.
                account = self.accounts.mark_douyin_auth_invalid(
                    operation['account_id'], message, connection=conn)
            conn.execute('''UPDATE crawler_account_operations
                SET state=?,result_auth_revision=?,error_code=?,resolved_at=?
                WHERE operation_token=? AND state='pending' ''',
                (outcome, account['auth_state_revision'],
                 'AUTHENTICATION_FAILED' if outcome == 'auth_failed' else '', _now(), token))
            return _get(conn, token)

    def record_stopped(self, account_id, login_operation_id, account_handle):
        """Seal stopped proof under the original account/profile FD."""
        import os
        import fcntl
        from backend.task_admission.resources import account_lock_path
        from .crawler_route import assert_fresh_account_stopped
        actual = os.fstat(account_handle.fileno())
        wanted = account_lock_path('dy', account_id).stat()
        if (actual.st_dev, actual.st_ino) != (wanted.st_dev, wanted.st_ino):
            raise AccountOperationConflict()
        try:
            fcntl.flock(account_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise AccountOperationConflict() from error
        assert_fresh_account_stopped(account_id)
        with closing(self.accounts._connect(timeout=.05)) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            login = conn.execute('SELECT * FROM crawler_login_operations WHERE id=?', (login_operation_id,)).fetchone()
            if login is None or login['account_id'] != account_id or login['stage'] != 'created':
                raise AccountOperationConflict()
            tokens = json.dumps(sorted(row['operation_token'] for row in _pending(conn, account_id)))
            old = conn.execute('SELECT * FROM crawler_account_auth_recoveries WHERE login_operation_id=?', (login_operation_id,)).fetchone()
            if old:
                if old['account_id'] != account_id or old['pending_tokens'] != tokens:
                    raise AccountOperationConflict()
                return
            conn.execute('INSERT INTO crawler_account_auth_recoveries VALUES (?,?,?,?)',
                         (login_operation_id, account_id, tokens, _now()))

    def resolve_after_auth(self, connection, account_id, *, expected_auth_revision,
                           profile_generation, login_operation_id):
        """Resolve only inside an already verified login commit transaction.

        Resource recovery, an account save, or a newer revision alone is not
        proof. The caller writes the existing login's committed result first;
        both records and its credential update then commit atomically.
        """
        if not connection.in_transaction:
            raise AccountOperationConflict()
        pending = _pending(connection, account_id)
        if not pending:
            return 0
        proof = connection.execute('SELECT * FROM crawler_account_auth_recoveries WHERE login_operation_id=?', (login_operation_id,)).fetchone()
        if (proof is None or proof['account_id'] != account_id
                or sorted(json.loads(proof['pending_tokens'])) != sorted(row['operation_token'] for row in pending)):
            raise AccountOperationConflict()
        login = connection.execute(
            'SELECT * FROM crawler_login_operations WHERE id=?', (login_operation_id,)).fetchone()
        account = self.accounts.get(account_id, connection=connection)
        if (login is None or not account or login['stage'] != 'committed'
                or login['account_id'] != account_id
                or login['expected_auth_revision'] != expected_auth_revision
                or login['profile_generation'] != profile_generation
                or not login['profile_authority_established']
                or not login['verified_platform_account_id']
                or login['verified_platform_account_id'] != account['platform_account_id']
                or account['status'] != 'active'
                or account['auth_state_revision'] < expected_auth_revision
                or account.get('profile_generation') != profile_generation
                or account.get('auth_source_generation') != profile_generation):
            raise AccountOperationConflict()
        if any(row['expected_auth_revision'] > expected_auth_revision
               or row['created_at'] > login['created_at'] for row in pending):
            raise AccountOperationConflict()
        # A verified new Profile generation supersedes older generations too.
        # Old settlement tokens subsequently conflict with state='recovered'.
        return connection.execute('''UPDATE crawler_account_operations
            SET state='recovered',result_auth_revision=?,recovery_operation_id=?,resolved_at=?
            WHERE account_id=? AND state='pending' ''',
            (account['auth_state_revision'], login_operation_id, _now(), account_id)).rowcount
