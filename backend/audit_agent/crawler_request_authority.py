"""App-owner authority for one child, carried only by a private AF_UNIX FD.

No listening address, database copies or account locks live here. Closing a
channel never declares a live child dead and never releases its account lock.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import secrets
import socket
import sqlite3
import sys
import threading
import time
from pathlib import Path

MAX_FRAME = 16384
_DATABASE_RETRY_OPERATIONS = frozenset({"browser_validate", "check_stop", "reserve", "consume", "renew_request"})
_DATABASE_RETRY_PAUSE = 0.1

_OWNER_OPERATIONS = frozenset({
    "initialize", "cache_lookup", "check_stop", "fail", "browser_validate",
    "probe_reserve", "probe_confirm", "probe_snapshot", "make_gate", "authorize_pinned_context", "close_pinned_context", "reserve",
    "consume", "release", "renew_request", "cooldown", "gate_snapshot", "trial_operation",
    "trial_begin_media", "trial_media_timeout", "trial_media_bytes", "trial_finish_media",
    "trial_snapshot",
})


_ECHO_OPERATIONS = frozenset({
    "initialize", "check_stop", "fail", "browser_validate",
    "probe_reserve", "probe_confirm", "probe_snapshot",
})
_LOGIN_OPERATIONS = _ECHO_OPERATIONS | {
    "make_gate", "reserve", "consume", "release", "renew_request",
}
_LOGIN_REQUEST_KINDS = frozenset({"login_action", "login_navigation"})


def _log_owner_failure(operation, error):
    """Owner-only diagnostics: fixed fields, never exception text or payload."""
    operation = (
        operation
        if isinstance(operation, str) and operation in _OWNER_OPERATIONS
        else "unknown"
    )
    exception_class = type(error).__name__
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", exception_class):
        exception_class = "Exception"
    if isinstance(error, sqlite3.OperationalError):
        category = "database_operational"
    elif isinstance(error, sqlite3.Error):
        category = "database"
    elif isinstance(error, TimeoutError):
        category = "timeout"
    elif isinstance(error, OSError):
        category = "os"
    elif isinstance(error, (ValueError, TypeError, KeyError)):
        category = "validation"
    elif isinstance(error, RuntimeError):
        category = "runtime"
    else:
        category = "unexpected"
    logging.getLogger(__name__).warning(
        "CRAWLER_AUTHORITY_FAILURE operation=%s exception_class=%s category=%s",
        operation,
        exception_class,
        category,
    )



def ensure_owner_request_policy(db_path):
    """Seed only a missing global policy; existing limits/history remain authoritative."""
    from tools.persistent_request_gate import RequestScheduler

    from .config import settings

    defaults = [settings.request_min_interval, settings.requests_per_minute,
                settings.request_concurrency, settings.media_request_interval]
    for _ in range(3):
        with sqlite3.connect(db_path, timeout=.2) as db:
            exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='request_scheduler_policy'").fetchone()
            row = db.execute("SELECT limits_json FROM request_scheduler_policy WHERE platform='dy'").fetchone() if exists else None
        limits = json.loads(row[0]) if row else defaults
        if (not isinstance(limits,list) or len(limits)!=4
                or any(type(value) not in (int,float) or not math.isfinite(value) for value in limits)
                or min(limits[0],limits[3])<0 or min(limits[1],limits[2])<1
                or any(int(limits[index])!=limits[index] for index in (1,2))):
            raise RuntimeError('SCHEDULER_POLICY_CONFLICT')
        try:
            return RequestScheduler(db_path,platform='dy',min_interval=limits[0],per_minute=limits[1],
                max_concurrency=limits[2],media_interval=limits[3],
                cooldown_seconds=settings.request_cooldown_seconds,replace_policy=False)
        except ValueError:
            # Another owner may have registered the row between read and API
            # transaction. Re-read; never overwrite the winner or its counters.
            continue
    raise RuntimeError('SCHEDULER_POLICY_CONFLICT')


def tighten_owner_account_policy(session):
    """Only narrow existing account/degraded-exit policies, retaining all history."""
    def valid(value):
        if (not isinstance(value,list) or len(value)!=4
                or any(type(item) not in (int,float) or not math.isfinite(item) for item in value)
                or min(value[0],value[3])<0 or min(value[1],value[2])<1
                or any(int(value[index])!=value[index] for index in (1,2))):
            raise RuntimeError('SCHEDULER_POLICY_CONFLICT')
        return value

    parent = session._account_policy
    if (not isinstance(parent,dict) or set(parent)!={'min_interval','per_minute'}
            or type(parent['min_interval']) not in (int,float)
            or not math.isfinite(parent['min_interval']) or parent['min_interval']<0
            or type(parent['per_minute']) is not int or parent['per_minute']<1):
        raise RuntimeError('SCHEDULER_POLICY_CONFLICT')
    scopes = (session.business_scopes() if getattr(session.snapshot, 'local_direct_pinned', False)
              else session.guard.require_business(session.receipt, session.context_id))
    with sqlite3.connect(session.snapshot.scheduler_db_path,timeout=.2) as db:
        db.execute('BEGIN IMMEDIATE')
        baseline_row=db.execute("SELECT limits_json FROM request_scheduler_policy WHERE platform='dy'").fetchone()
        if baseline_row is None:
            raise RuntimeError('SCHEDULER_POLICY_CONFLICT')
        baseline=valid(json.loads(baseline_row[0]))
        for scope in scopes:
            if scope=='dy:account:'+session.snapshot.account_id:
                target=[max(baseline[0],parent['min_interval']),min(baseline[1],parent['per_minute']),baseline[2],baseline[3]]
                if session.snapshot.route_mode=='direct_degraded':
                    target[0],target[1]=max(target[0],9),min(target[1],6)
            elif session.snapshot.route_mode=='direct_degraded' and scope.startswith('dy:service_exit:'):
                target=[max(baseline[0],9),min(baseline[1],6),baseline[2],baseline[3]]
            else:
                continue
            row=db.execute('SELECT limits_json FROM request_scheduler_policy WHERE platform=?',(scope,)).fetchone()
            if row is None:
                continue
            existing=valid(json.loads(row[0]))
            stricter=[max(existing[0],target[0]),min(existing[1],target[1]),
                      min(existing[2],target[2]),max(existing[3],target[3])]
            if stricter!=existing:
                db.execute('UPDATE request_scheduler_policy SET limits_json=? WHERE platform=?',
                    (json.dumps(stricter,allow_nan=False),scope))


def process_identity(pid):
    """PID plus kernel start identity prevents accepting a recycled PID."""
    if type(pid) is not int or pid < 1:
        raise ValueError("AUTHORITY_CHILD_INVALID")
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        return stat[stat.rfind(")") + 2 :].split()[19]
    except FileNotFoundError:
        # macOS has no /proc. ps is read-only and works for nonroot workers.
        import subprocess

        value = subprocess.check_output(
            ["ps", "-p", str(pid), "-o", "lstart="], text=True
        ).strip()
        if not value:
            raise ValueError("AUTHORITY_CHILD_INVALID")
        return value


class RequestAuthority:
    def __init__(self, snapshot, *, crawler_root, session_options=None):
        self.snapshot = snapshot
        from backend.audit_agent.crawler_read_operation import current_read_operation
        self.read_operation = current_read_operation()
        from backend.investigation_creation.execution_health import current_health
        root = str(Path(crawler_root).resolve())
        if root not in sys.path:
            sys.path.insert(0, root)
        from tools.authority_ledger import initialize

        self.options = dict(session_options or {})
        self.execution_health = self.options.pop("execution_health", None) or current_health()
        self._pinned_context_issued = False
        # Fixed by the parent before the child inherits this channel. A child
        # cannot choose a different purpose in initialize or reserve payloads.
        self.allowed_operations = None
        if self.options.pop("interactive_channel", False):
            self.allowed_operations = _ECHO_OPERATIONS if self.options.get("maintenance_only") else _LOGIN_OPERATIONS
        self.initial_ack = self.options.pop("initial_ack", None)
        if snapshot.managed and not (
            callable(self.initial_ack) or isinstance(self.initial_ack, dict)
        ):
            raise ValueError("AUTHORITY_INITIAL_TICKET_REQUIRED")
        if isinstance(self.initial_ack, dict):
            self.initial_ack = dict(self.initial_ack)
        reusable_db = self.options.pop("reusable_db", "")
        outputs_root = self.options.pop("reusable_outputs_root", "")
        self.reusable_db = str(Path(reusable_db).resolve()) if reusable_db else ""
        self.reusable_outputs_root = (
            str(Path(outputs_root).resolve()) if outputs_root else ""
        )
        self.current_task_id = self.options.pop("current_task_id", "")
        self.keywords = tuple(self.options.pop("keywords", ()))
        if (
            self.reusable_db
            and (
                not self.reusable_outputs_root
                or not self.current_task_id
                or not self.keywords
            )
            or len(self.keywords) > 100
            or any(
                not isinstance(word, str) or not 0 < len(word) <= 512
                for word in self.keywords
            )
        ):
            raise ValueError("AUTHORITY_CACHE_INVALID")
        self.parent, self.child = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self.parent.settimeout(0.5)
        self.parent.set_inheritable(False)
        self.child.set_inheritable(False)
        self.channel = secrets.token_hex(16)
        self.env = {
            "MEDIACRAWLER_REQUEST_AUTHORITY_FD": str(self.child.fileno()),
            "MEDIACRAWLER_REQUEST_AUTHORITY_CHANNEL": self.channel,
        }
        self.pass_fds = (self.child.fileno(),)
        self.identity = {
            key: getattr(snapshot, key)
            for key in (
                "account_id",
                "owner_id",
                "operation_id",
                "lease_id",
                "lease_version",
                "snapshot_digest",
                "context_id",
            )
        }
        self.pid = self.start_identity = None
        self.ready = threading.Event()
        self.closed = threading.Event()
        self.session = None
        self._initial_ticket_approved = False
        self.sequence = 0
        self.cache = {}
        self.seen = {}
        self.owned_tokens = set()
        self.media_grants = {}
        self.trial_tokens = set()
        try:
            with sqlite3.connect(snapshot.scheduler_db_path, timeout=0.2) as db:
                initialize(db)
        except BaseException:
            self.parent.close()
            self.child.close()
            raise
        self.thread = threading.Thread(
            target=self._serve, name="crawler-request-authority", daemon=True
        )
        self.thread.start()

    def pinned_context_live(self, snapshot, child_pid):
        session = self.session
        return bool(self.pid == child_pid and not self.closed.is_set()
                    and self.snapshot.snapshot_digest == snapshot.snapshot_digest
                    and session is not None and session.pinned_context_active and session._gate is not None)

    def bind_child(self, pid):
        if self.pid is not None or self.closed.is_set():
            raise ValueError("AUTHORITY_ALREADY_BOUND")
        self.start_identity = process_identity(pid)
        self.pid = pid
        self.child.close()
        self.ready.set()

    def close(self):
        self.closed.set()
        self.ready.set()
        for stream in (self.parent, self.child):
            try:
                stream.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            stream.close()
        # Tokens are deliberately retained while the real child remains alive.
        # Existing scheduler process-death cleanup frees capacity afterwards.

    def _alive(self):
        return (
            self.pid is not None and process_identity(self.pid) == self.start_identity
        )

    def _serve(self):
        raw = bytearray()
        self.ready.wait(10)
        try:
            if self.pid is None:
                return
            while not self.closed.is_set():
                try:
                    chunk = self.parent.recv(4096)
                except TimeoutError:
                    continue
                if not chunk:
                    return
                raw.extend(chunk)
                if len(raw) > MAX_FRAME:
                    return
                while b"\n" in raw:
                    frame, _, rest = raw.partition(b"\n")
                    raw = bytearray(rest)
                    request = json.loads(frame)
                    request_id = request.get("request_id")
                    try:
                        result = self._dispatch(request)
                        response = {"request_id": request_id, "ok": True, "result": result}
                    except Exception as exc:  # noqa: BLE001 - Protocol boundary redacts arbitrary owner errors and fails closed.
                        _log_owner_failure(request.get("operation"), exc)
                        code = getattr(exc, "code", str(exc))
                        allowed = {
                            "PROXY_UNAVAILABLE",
                            "PROXY_REVISION_MISMATCH",
                            "PROXY_CONFIG_INVALID",
                            "PROBE_BUDGET_EXHAUSTED",
                            "PROXY_EXIT_CHANGED",
                            "SCHEDULER_POLICY_CONFLICT",
                            "SCHEDULER_DATABASE_BUSY",
                            "PROXY_AUTH_FAILED",
                            "PROXY_EXPIRED",
                            "PROXY_TRANSPORT_FAILED",
                            "PROXY_CONNECTION_REFUSED",
                        }
                        response = {
                            "request_id": request_id,
                            "ok": False,
                            "error": code if code in allowed else "PROXY_UNAVAILABLE",
                        }
                        proof = getattr(exc, 'startup_rejection', None)
                        if proof is not None and self.read_operation is not None and self.read_operation.accepts_startup_rejection({'startup_rejection': proof}):
                            response['error'] = 'ROUTE_START_EXPIRED'
                            response['startup_rejection'] = proof
                        if code == "SCHEDULER_DATABASE_BUSY" and getattr(exc, "retryable", False) is True:
                            try:
                                retry_until = self._recovery_deadline(request, claim_read=getattr(exc, "retry_phase", None) == "execution_claim")
                            except Exception:
                                response["error"] = "PROXY_UNAVAILABLE"
                            else:
                                response["retryable"] = True
                                if getattr(exc, "retry_phase", None) == "execution_claim":
                                    response["retry_phase"] = "execution_claim"
                                if retry_until is not None:
                                    response["retry_until"] = retry_until
                    data = (
                        json.dumps(response, allow_nan=False, separators=(",", ":"))
                        + "\n"
                    ).encode()
                    if len(data) > MAX_FRAME:
                        return
                    self.parent.sendall(data)
        except (OSError, ValueError, TypeError):
            pass
        finally:
            self.close()

    def _recovery_deadline(self, request, *, claim_read=False):
        """Bound this wait by confirmed leases, without changing their TTL."""
        now = time.time()
        deadlines = []
        health = getattr(self, "execution_health", None)
        if health is not None:
            health.check()
            deadlines.append(now + max(0, health.deadline - time.monotonic()))
        ack = getattr(self.session, "_lease_ack", None)
        if self.snapshot.managed:
            if isinstance(ack, dict):
                deadlines.append(ack["expires_at"])
            elif not claim_read:
                return None
            # Before initialize no route work has occurred. Only a confirmed
            # execution window may bound retry of that preceding ownership read.
        if self.snapshot.expires_at is not None:
            deadlines.append(self.snapshot.expires_at)
        operation, payload = request["operation"], request["payload"]
        if operation == "consume":
            matches = [result["grant_expires_at"] for _, result in self.cache.values()
                       if isinstance(result, dict) and result.get("grant") == payload.get("grant")
                       and "grant_expires_at" in result]
            if not matches:
                return None
            deadlines.extend(matches)
        if operation == "renew_request":
            matches = [grant["expires_at"] for grant in self.media_grants.values()
                       if grant["consumed"] and not grant["released"]
                       and grant["tokens"] == payload.get("scope_tokens")
                       and "expires_at" in grant]
            if not matches:
                return None
            # Conservative wait bound only: expiry never frees a live process's capacity.
            deadlines.extend(matches)
        if not deadlines:
            return None
        if any(type(value) not in (int, float) or not math.isfinite(value)
               for value in deadlines) or min(deadlines) <= now:
            raise RuntimeError("PROXY_UNAVAILABLE")
        return min(deadlines)

    def _dispatch(self, frame):
        if (
            set(frame)
            != {
                "version",
                "channel",
                "sequence",
                "request_id",
                "identity",
                "pid",
                "deadline",
                "operation",
                "payload",
            }
            or frame["version"] != 1
            or frame["channel"] != self.channel
            or frame["identity"] != self.identity
            or frame["pid"] != self.pid
            or not self._alive()
            or type(frame["sequence"]) is not int
            or frame["sequence"] != self.sequence + 1
            or type(frame["deadline"]) not in (float, int)
            or not math.isfinite(frame["deadline"])
            or not time.time() < frame["deadline"] <= time.time() + 6
            or not isinstance(frame["request_id"], str)
            or len(frame["request_id"]) != 32
            or not isinstance(frame["payload"], dict)
        ):
            raise RuntimeError("PROXY_REVISION_MISMATCH")
        self.sequence = frame["sequence"]
        operation, payload = frame["operation"], frame["payload"]
        # Loss stops new work, not cleanup or recording already incurred usage.
        health = getattr(self, "execution_health", None)
        if health is not None and operation not in {
            "release", "close_pinned_context", "fail", "cooldown",
            "trial_finish_media", "trial_media_timeout", "trial_media_bytes",
        }:
            # One bounded read, before opening any route/request transaction.
            # Retries belong to the RPC protocol, never this serial owner thread.
            health.check()
            if time.monotonic() < getattr(self, "_claim_retry_after", 0):
                error = RuntimeError("SCHEDULER_DATABASE_BUSY")
                error.retryable = True
                error.retry_phase = "execution_claim"
                raise error
            try:
                health.checkpoint_once(timeout=.2)
            except sqlite3.Error as exc:
                if getattr(exc, "execution_claim_read_closed", False):
                    exc.reservation_step = "claim_read"
                    exc.reservation_rolled_back = True
                try:
                    self._retry_database_error(exc, operation=operation, stage="execution_claim",
                        retries=0, started=time.monotonic(), deadline=frame["deadline"])
                except RuntimeError as busy:
                    if getattr(busy, "retryable", False):
                        self._claim_retry_after = time.monotonic() + _DATABASE_RETRY_PAUSE
                        busy.retry_phase = "execution_claim"
                    raise
        if self.allowed_operations is not None and (
            operation not in self.allowed_operations
            or operation == "reserve" and payload.get("operation") not in _LOGIN_REQUEST_KINDS
        ):
            raise RuntimeError("PROXY_UNAVAILABLE")
        digest = hashlib.sha256(
            json.dumps([operation, payload], sort_keys=True, allow_nan=False).encode()
        ).hexdigest()
        request_id = frame["request_id"]
        if request_id in self.seen and self.seen[request_id] != digest:
            raise RuntimeError("PROXY_REVISION_MISMATCH")
        if request_id not in self.seen and len(self.seen) >= 20000:
            raise RuntimeError("PROXY_UNAVAILABLE")
        self.seen[request_id] = digest
        if request_id in self.cache and operation != "browser_validate":
            if (getattr(self.snapshot, 'local_direct_pinned', False)
                    and operation in {'authorize_pinned_context', 'browser_validate', 'reserve', 'consume', 'renew_request'}
                    and not self.pinned_context_live(self.snapshot, self.pid)):
                raise RuntimeError('PROXY_UNAVAILABLE')
            previous_digest, result = self.cache[request_id]
            if previous_digest != digest:
                raise RuntimeError("PROXY_REVISION_MISMATCH")
            return result
        if len(self.cache) >= 20000:
            raise RuntimeError("PROXY_UNAVAILABLE")
        request = {
            "channel": self.channel,
            "request_id": request_id,
            "digest": digest,
            "pid": self.pid,
            "start_identity": self.start_identity,
            "deadline": frame["deadline"],
        }
        from tools.authority_ledger import owner_access

        token = owner_access.set(True)
        try:
            if operation in _DATABASE_RETRY_OPERATIONS:
                self._check_validation_lifetime(frame["deadline"])
                if time.monotonic() < getattr(self, "_database_retry_after", 0):
                    error = RuntimeError("SCHEDULER_DATABASE_BUSY")
                    error.retryable = True
                    raise error
            try:
                result = self._execute(operation, payload, request)
            except sqlite3.Error as exc:
                if operation not in _DATABASE_RETRY_OPERATIONS:
                    raise
                self._retry_database_error(exc, operation=operation, stage=operation,
                    retries=0, started=time.monotonic(), deadline=frame["deadline"])
        finally:
            owner_access.reset(token)
        # A completed safety decision must never authorize a later replay.
        if operation != "browser_validate":
            self.cache[request_id] = digest, result
        return result

    def _reserve(self, payload, request):
        from tools.persistent_request_gate import _try_reserve_scopes
        from tools.request_authority import REQUEST_KINDS

        lease = payload.get("lease_seconds")
        if lease is not None and (type(lease) not in (int, float) or not 0 < lease <= 3630):
            raise ValueError("invalid lease")
        if payload.get("operation") not in REQUEST_KINDS:
            raise ValueError("invalid operation")

        session = self.session
        started = time.monotonic()
        deadline = request.get("deadline", float("inf"))
        stage = "browser_safety"
        try:
            session._validate_browser_safety()
            if session._gate is None or self.closed.is_set():
                raise RuntimeError("PROXY_UNAVAILABLE")
            if time.time() >= deadline:
                raise TimeoutError("request deadline expired")
            stage = "reserve_scopes"
            return _try_reserve_scopes(
                self.snapshot.scheduler_db_path, session._gate.scope_ids,
                payload["operation"], lease, time.time(),
                safety_fence=session._safety_fence(), authority=request, clock=time.time,
            )
        except sqlite3.Error as exc:
            if (getattr(exc, "reservation_step", None) == "commit"
                    and not getattr(exc, "reservation_rolled_back", False)):
                # Read this exact committed decision, never re-reserve after an
                # unknown write. A missing/unreadable result remains unknown.
                from contextlib import closing
                from tools.authority_ledger import lookup
                try:
                    with closing(sqlite3.connect(Path(self.snapshot.scheduler_db_path).resolve().as_uri()
                                                 + "?mode=ro", uri=True, timeout=.2)) as reader:
                        result = lookup(reader, request)
                    if (result is not None and result.get("grant_expires_at", 0) > time.time()):
                        self._check_validation_lifetime(deadline)
                        session._validate_browser_safety()
                        return result
                except (sqlite3.Error, ValueError, KeyError, TypeError):
                    pass
            self._retry_database_error(exc, operation="reserve", stage=stage,
                                       retries=0, started=started, deadline=deadline)

    def _retry_database_error(self, exc, *, operation, stage, retries, started, deadline):
        """Retry only known rolled-back contention; never sleep holding a transaction."""
        code = getattr(exc, "sqlite_errorcode", None)
        code = code if type(code) is int else None
        busy = (isinstance(exc, sqlite3.OperationalError) and code is not None
                and (code & 0xff) == sqlite3.SQLITE_BUSY)
        rolled_back = getattr(exc, "reservation_rolled_back", False) is True
        retry = busy and rolled_back and deadline > time.time()
        step = getattr(exc, "reservation_step", "unclassified")
        if step not in {"attach", "begin", "body", "commit", "rollback", "health_read", "ticket_read", "auth_read", "claim_read"}:
            step = "unclassified"
        name = getattr(exc, "sqlite_errorname", "unknown")
        if not isinstance(name, str) or not re.fullmatch(r"SQLITE_[A-Z0-9_]{1,64}", name):
            name = "unknown"
        logging.getLogger(__name__).warning(
            "%s stage=%s step=%s sqlite_code=%s retries=%d elapsed_ms=%d action=%s sqlite_name=%s rolled_back=%s",
            "CRAWLER_RESERVE_DATABASE" if operation == "reserve" else "CRAWLER_BROWSER_DATABASE",
            stage, step, code, retries, int((time.monotonic() - started) * 1000),
            "retry" if retry else ("exhausted" if busy else "failed"), name, rolled_back,
        )
        if busy:
            error = RuntimeError("SCHEDULER_DATABASE_BUSY")
            if retry:
                self._database_retry_after = time.monotonic() + _DATABASE_RETRY_PAUSE
                error.retryable = True
            raise error from exc
        raise exc

    def _validate_browser(self, request):
        started = time.monotonic()
        deadline = request["deadline"]
        self._check_validation_lifetime(deadline)
        try:
            # Each attempt rechecks revocation, expiry, and current DB safety.
            self.session._validate_browser_safety()
        except sqlite3.Error as exc:
            self._retry_database_error(exc, operation="browser_validate", stage="browser_safety",
                                       retries=0, started=started, deadline=deadline)
        self._check_validation_lifetime(deadline)
        return None

    def _check_validation_lifetime(self, deadline):
        health = getattr(self, "execution_health", None)
        if health is not None:
            health.check()
        if self.closed.is_set() or not self._alive():
            raise RuntimeError("PROXY_UNAVAILABLE")
        if time.time() >= deadline:
            raise TimeoutError("request deadline expired")
        self.snapshot.require_not_expired(allow_unknown=True)

    def _execute(self, operation, payload, request):
        from tools.bound_proxy import BoundProxySession
        from tools.collection_route import ProbeReceipt
        from tools.persistent_request_gate import (
            release_scope_tokens,
            validate_safety_connection,
            reservation_transaction,
        )

        if operation == "initialize":
            if self.session is not None:
                raise RuntimeError("PROXY_REVISION_MISMATCH")
            options = dict(self.options)
            options["authority_owner"] = True
            if self.snapshot.managed and self.initial_ack is not None:
                from backend.audit_agent.crawler_route import RouteStartupRejected
                try:
                    options["ack"] = (
                        self.initial_ack()
                        if callable(self.initial_ack)
                        else self.initial_ack
                    )
                except RouteStartupRejected as error:
                    if (self.read_operation is None or error.stage != 'authority_initialize'
                            or self._initial_ticket_approved):
                        raise
                    # No session construction or policy initialization has begun.
                    error.startup_rejection = self.read_operation.register_startup_rejection(
                        stage=error.stage, snapshot=self.snapshot, health=self.execution_health,
                        pid=self.pid, request={**{key: request[key] for key in (
                            'request_id', 'channel', 'pid', 'start_identity', 'digest')},
                            'operation': operation, 'identity': self.identity})
                    raise
                self._initial_ticket_approved = True
            if options.get('reuse_existing_policy'):
                ensure_owner_request_policy(self.snapshot.scheduler_db_path)
            self.session = BoundProxySession(self.snapshot, **options)
            return {"trial_enabled": bool(self.options.get("trial_id"))}
        session = self.session
        if session is None:
            raise RuntimeError("PROXY_UNAVAILABLE")
        if session.maintenance_only and (
            operation
            in {
                "make_gate",
                "reserve",
                "consume",
                "release",
                "renew_request",
                "cooldown",
                "gate_snapshot",
            }
            or operation.startswith("trial_")
        ):
            raise RuntimeError("PROXY_UNAVAILABLE")
        pinned = getattr(self.snapshot, 'local_direct_pinned', False)
        if operation in {'authorize_pinned_context', 'close_pinned_context'}:
            if (not pinned or payload or session.maintenance_only or self.options.get('trial_id')
                    or not self.options.get('investigation_collection')):
                raise RuntimeError('PROXY_UNAVAILABLE')
            if operation == 'close_pinned_context':
                session.revoke_pinned_context()
                return None
            if self._pinned_context_issued:
                raise RuntimeError('PROXY_REVISION_MISMATCH')
            self._pinned_context_issued = True
            session.check_stop()
            session.authorize_pinned_context(self.snapshot.context_id)
            try:
                session._validate_browser_safety()
                if session._reuse_existing_policy:
                    tighten_owner_account_policy(session)
                session._gate = session._make_gate()
            except BaseException:
                session.revoke_pinned_context()
                raise
            return {'trial_enabled': False}
        if pinned:
            if operation in {'probe_reserve', 'probe_confirm', 'make_gate'}:
                raise RuntimeError('PROXY_UNAVAILABLE')
            if operation in {'browser_validate', 'reserve', 'consume', 'renew_request'} and not session.pinned_context_active:
                raise RuntimeError('PROXY_UNAVAILABLE')
        if operation == "cache_lookup":
            return self._cache_lookup(payload)
        if operation == "check_stop":
            session.check_stop()
            return {"ack": session._lease_ack}
        if operation == "fail":
            return session.fail(payload["code"]).code
        if operation == "browser_validate":
            return self._validate_browser(request)
        if operation == "probe_reserve":
            session.check_stop()
            return session.budget.reserve(**payload)
        if operation == "probe_confirm":
            return session.budget.confirm_baseline(self.snapshot, payload["ip"])
        if operation == "probe_snapshot":
            return session.budget.snapshot()
        if operation == "make_gate":
            receipt = ProbeReceipt(**payload["receipt"])
            session.guard.confirm_pair(
                receipt.context_id,
                receipt.ip,
                receipt.ip,
                observed_at=receipt.observed_at,
            )
            session.receipt, session.context_id = receipt, receipt.context_id
            if session._reuse_existing_policy:
                tighten_owner_account_policy(session)
            session._gate = session._make_gate()
            from tools.trial_limits import from_env

            session.trial_limits = from_env(
                self.snapshot.scheduler_db_path,
                env={"MEDIACRAWLER_PROXY_TRIAL_ID": self.options.get("trial_id", "")},
            )
            if session.trial_limits is not None:
                session.trial_limits.owner_pid = self.pid
            return {"trial_enabled": session.trial_limits is not None}
        if operation == "reserve":
            result = self._reserve(payload, request)
            if result["delay"] == 0:
                self.owned_tokens.update(result["scope_tokens"].items())
                if payload['operation'] == 'media' and result['scope_tokens']:
                    self.media_grants[result['grant']] = {
                        'tokens': dict(result['scope_tokens']), 'consumed': False, 'released': False,
                        'expires_at': result['grant_expires_at'] - 5 + payload['lease_seconds'],
                    }
            return result
        if operation == "consume":
            session.check_stop()
            now = time.time()
            fence = session._safety_fence()
            with reservation_transaction(sqlite3.connect(self.snapshot.scheduler_db_path, timeout=0.2), fence) as db:
                validate_safety_connection(db, fence, now)
                for scope in session._gate.scope_ids:
                    row = db.execute(
                        "SELECT cooldown_until FROM request_scheduler_state WHERE platform=?",
                        (scope,),
                    ).fetchone()
                    if row and row[0] > now:
                        raise RuntimeError("PROXY_UNAVAILABLE")
                row = db.execute(
                    "SELECT expires_at,consumed FROM crawler_authority_ledger WHERE channel=? AND grant=?",
                    (self.channel, payload["grant"]),
                ).fetchone()
                if not row or row[1] or row[0] <= now:
                    raise RuntimeError("PROXY_UNAVAILABLE")
                db.execute(
                    "UPDATE crawler_authority_ledger SET consumed=1 WHERE channel=? AND grant=?",
                    (self.channel, payload["grant"]),
                )
            media_grant = self.media_grants.get(payload['grant'])
            if media_grant is not None:
                media_grant['consumed'] = True
            return None
        if operation == 'renew_request':
            if set(payload) != {'scope_tokens'} or not isinstance(payload['scope_tokens'],dict):
                raise RuntimeError('PROXY_REVISION_MISMATCH')
            tokens = payload['scope_tokens']
            matched = next((grant for grant in self.media_grants.values()
                            if grant['consumed'] and not grant['released']
                            and tokens and grant['tokens'] == tokens), None)
            if matched is None:
                raise RuntimeError('PROXY_REVISION_MISMATCH')
            session.check_stop()
            session._validate_browser_safety()
            from tools.persistent_request_gate import renew_scope_tokens
            result = renew_scope_tokens(self.snapshot.scheduler_db_path,tokens,
                pid=self.pid,start_identity=self.start_identity,safety_fence=session._safety_fence())
            matched['expires_at'] = result['expires_at']
            return result
        if operation == "release":
            tokens = payload["scope_tokens"]
            if not isinstance(tokens, dict) or any(
                (scope, token) not in self.owned_tokens
                for scope, token in tokens.items()
            ):
                raise RuntimeError("PROXY_REVISION_MISMATCH")
            release_scope_tokens(self.snapshot.scheduler_db_path, tokens)
            for grant in self.media_grants.values():
                if any(grant['tokens'].get(scope) == token for scope,token in tokens.items()):
                    grant['released'] = True
            return None
        if operation == "cooldown":
            return session._gate.enter_cooldown(**payload)
        if operation == "gate_snapshot":
            return session._gate.snapshots()
        if operation.startswith("trial_") and session.trial_limits is not None:
            method = {
                "trial_operation": "reserve_operation",
                "trial_begin_media": "begin_media",
                "trial_media_timeout": "media_timeout",
                "trial_media_bytes": "reserve_media_bytes",
                "trial_finish_media": "finish_media",
                "trial_snapshot": "snapshot",
            }.get(operation)
            if method is None or (
                "token" in payload and payload["token"] not in self.trial_tokens
            ):
                raise RuntimeError("PROXY_UNAVAILABLE")
            result = getattr(session.trial_limits, method)(**payload)
            if operation == "trial_begin_media":
                self.trial_tokens.add(result)
            return result
        raise RuntimeError("PROXY_UNAVAILABLE")

    def _cache_lookup(self, payload):
        if not self.reusable_db:
            return {"ids": [], "next_offset": None}
        keyword = payload.get("keyword")
        if keyword not in self.keywords:
            raise RuntimeError("PROXY_REVISION_MISMATCH")
        from urllib.parse import quote

        from tools.reusable_content import reusable_aweme_is_complete

        with sqlite3.connect(
            "file:" + quote(self.reusable_db) + "?mode=ro", uri=True, timeout=0.2
        ) as db:
            if "ids" in payload:
                if set(payload) != {"keyword", "ids"}:
                    raise ValueError("invalid cache request")
                ids = payload["ids"]
                if (
                    not isinstance(ids, list)
                    or len(ids) > 100
                    or any(
                        not isinstance(value, str)
                        or not value.isdigit()
                        or len(value) > 32
                        for value in ids
                    )
                ):
                    raise ValueError("invalid cache IDs")
                if not ids:
                    return {"ids": [], "next_offset": None}
                placeholders = ",".join("?" for _ in ids)
                rows = db.execute(
                    "SELECT content_key,raw_item_path FROM contents WHERE platform='dy' AND collection_status='complete' AND content_key IN ("
                    + placeholders
                    + ")",
                    ids,
                ).fetchall()
                next_offset = None
            else:
                if set(payload) != {"keyword", "offset", "limit"}:
                    raise ValueError("invalid cache request")
                offset, limit = payload["offset"], payload["limit"]
                if (
                    type(offset) is not int
                    or not 0 <= offset <= 1000000
                    or type(limit) is not int
                    or not 1 <= limit <= 128
                ):
                    raise ValueError("invalid cache range")
                rows = db.execute(
                    "SELECT c.content_key,c.raw_item_path FROM contents c JOIN content_matches m ON m.content_id=c.id WHERE c.platform='dy' AND c.collection_status='complete' AND m.task_id=? AND m.keyword=? ORDER BY c.id LIMIT ? OFFSET ?",
                    (self.current_task_id, keyword, limit, offset),
                ).fetchall()
                next_offset = offset + len(rows) if len(rows) == limit else None
        complete = sorted(
            {
                str(key)
                for key, path in rows
                if reusable_aweme_is_complete(
                    path, key, outputs_root=self.reusable_outputs_root
                )
            }
        )
        return {"ids": complete, "next_offset": next_offset}


def parent_authority_ticket(bundle, *, authority_retry=False, startup=False):
    """Read an ACK; short waits are opt-in only for retry-aware renewal calls."""
    snapshot = bundle.snapshot
    return bundle.route_operation_store.ticket(
        snapshot.operation_id,
        owner_id=bundle.owner_id,
        snapshot_digest=snapshot.snapshot_digest,
        context_id=snapshot.context_id,
        authority_retry=authority_retry,
        startup_snapshot=snapshot if startup else None,
    )


def parent_authority_renew_ticket(bundle, prior, *, authority_retry=True):
    """Renew as owner, preserving each caller's existing database wait policy.

    Child RPCs retry short reads in their protocol. Parent media calls have no
    RPC retry loop and use the ordinary database waits and execution checkpoint.
    """
    from .crawler_route import _check_bundle_execution, require_route_renewal

    require_route_renewal(bundle, authority_retry=authority_retry)
    current = parent_authority_ticket(bundle, authority_retry=authority_retry)
    _check_bundle_execution(bundle, authority_retry=authority_retry)
    if current["lease_version"] > prior["lease_version"]:
        return current
    if current["lease_version"] != prior["lease_version"]:
        raise RuntimeError("PROXY_REVISION_MISMATCH")
    try:
        renewed = bundle.route_operation_store.renew(
            secrets.token_hex(16),
            route_operation_id=bundle.snapshot.operation_id,
            owner_id=bundle.owner_id,
            lease_version=prior["lease_version"],
            authority_retry=authority_retry,
        )
    except ValueError:
        # A concurrent caller may have won the same CAS. Return only the already
        # committed newer ticket, never mint another lease or extend it twice.
        current = parent_authority_ticket(bundle, authority_retry=authority_retry)
        _check_bundle_execution(bundle, authority_retry=authority_retry)
        if current["lease_version"] > prior["lease_version"]:
            return current
        raise
    # Includes a committed command recovered after an unknown write result.
    # Authorization failures here are not CAS conflicts and must propagate.
    require_route_renewal(bundle, authority_retry=authority_retry)
    return renewed


def open_authority(snapshot, *, crawler_root, session_options=None):
    return RequestAuthority(
        snapshot, crawler_root=crawler_root, session_options=session_options
    )
