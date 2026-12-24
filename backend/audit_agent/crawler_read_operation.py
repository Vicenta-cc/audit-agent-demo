"""Opt-in terminal READ receipt; no retry policy or account mutation."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import json
import os
import tempfile
import stat
import secrets
import threading
from pathlib import Path

from .collection_recovery import Effect, FailureEvidence, FailureKind, FaultScope, Outcome

_current = ContextVar("crawler_read_operation", default=None)
FD_ENV = "MEDIACRAWLER_READ_RESULT_FD"
IDENTITY_ENV = "MEDIACRAWLER_READ_RESULT_IDENTITY"


@dataclass(frozen=True)
class ReadIdentity:
    operation_token: str
    account_id: str
    phase: str
    attempt_id: str
    payload_hash: str


class CrawlerReadError(RuntimeError):
    def __init__(self, operation):
        self.operation = operation
        super().__init__("CRAWLER_TYPED_READ_FAILED")

    @property
    def failure_evidence(self):
        return self.operation.failure_evidence


def validate_startup_rejection(proof, identity):
    if (not isinstance(proof, dict) or set(proof) != {
            'version', 'stage', 'code', 'identity', 'route', 'execution', 'child', 'request', 'nonce'}
            or type(proof['version']) is not int or proof['version'] != 1 or proof['stage'] not in {'route_ack', 'authority_initialize'}
            or proof['code'] != 'ROUTE_START_EXPIRED' or proof['identity'] != identity.__dict__
            or not isinstance(proof['nonce'], str) or len(proof['nonce']) != 32):
        raise ValueError('invalid startup rejection')
    route = proof['route']
    if (not isinstance(route, dict) or set(route) != {'account_id', 'owner_id', 'operation_id',
            'lease_id', 'lease_version', 'snapshot_digest', 'context_id'}
            or route['account_id'] != identity.account_id
            or type(route['lease_version']) is not int or route['lease_version'] < 1
            or any(not isinstance(v, str) or not v for k, v in route.items() if k != 'lease_version')
            or not isinstance(proof['execution'], dict) or set(proof['execution']) != {'run_id', 'claim_token'}
            or any(not isinstance(v, str) or not v for v in proof['execution'].values())
            or not isinstance(proof['child'], dict) or set(proof['child']) != {'pid', 'start_identity'}
            or type(proof['child']['pid']) is not int or proof['child']['pid'] < 1
            or not isinstance(proof['child']['start_identity'], str) or not proof['child']['start_identity']
            or not isinstance(proof['request'], dict) or not proof['request']):
        raise ValueError('invalid startup rejection identity')
    request = proof['request']
    if proof['stage'] == 'route_ack':
        expected = {key: route[key] for key in (
            'operation_id', 'owner_id', 'lease_version', 'snapshot_digest', 'context_id')}
        if request != dict(type='route_ack', **expected):
            raise ValueError('startup rejection request mismatch')
    elif (set(request) != {'request_id', 'channel', 'pid', 'start_identity', 'digest', 'operation', 'identity'}
            or request['operation'] != 'initialize' or request['identity'] != route
            or request['pid'] != proof['child']['pid']
            or request['start_identity'] != proof['child']['start_identity']
            or any(not isinstance(request[key], str) or not request[key]
                   for key in ('request_id', 'channel', 'digest'))):
        raise ValueError('startup rejection request mismatch')
    return proof


def validate_terminal_receipt(data, identity):
    """Validate producer evidence only; this does not prove process/Route drain."""
    record = json.loads(data)
    fields = {"version", "identity", "status", "kind", "scope", "code", "cleanup_complete", "producer_phase", "internal_startup_retries", "effect"}
    if record.get('kind') == 'startup_rejected':
        fields.add('startup_rejection')
    if set(record) != fields:
        raise ValueError("invalid terminal receipt")
    if type(record["version"]) is not int or record["version"] != 1 or record["identity"] != identity.__dict__ or record["cleanup_complete"] is not True:
        raise ValueError("invalid terminal receipt")
    if record["status"] not in {"success", "failed"}:
        raise ValueError("invalid terminal receipt")
    if type(record["internal_startup_retries"]) is not int or record["internal_startup_retries"] != 0 or record["producer_phase"] not in {"browser_start", "homepage", "login_readiness", "search", "detail", "creator", "unknown"}:
        raise ValueError("invalid terminal receipt")
    FailureKind(record["kind"])
    FaultScope(record["scope"])
    Effect(record["effect"])
    if not isinstance(record["code"], str) or len(record["code"]) > 128:
        raise ValueError("invalid terminal receipt")
    if record["status"] == "success" and (record["kind"] != "empty" or record["code"] != "READ_COMPLETE" or record["effect"] != "read"):
        raise ValueError("invalid terminal receipt")
    if record["status"] == "failed" and record["kind"] == "empty":
        raise ValueError("invalid terminal receipt")
    if record["kind"] in {"unknown_result", "unknown", "sqlite_busy"} and record["effect"] != "mutation":
        raise ValueError("invalid terminal receipt")
    if record['kind'] == 'startup_rejected':
        if (record['status'], record['scope'], record['code'], record['effect'], record['producer_phase']) != (
                'failed', 'unknown', 'ROUTE_START_EXPIRED', 'read', 'browser_start'):
            raise ValueError('invalid startup rejection classification')
        validate_startup_rejection(record['startup_rejection'], identity)
    return record


def read_terminal_receipt(path, identity):
    path = Path(path).absolute()
    if path.parent.resolve() != path.parent:
        raise ValueError("receipt directory must be canonical")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError("receipt must be private regular file")
        data = os.pread(fd, 8193, 0)
        if len(data) > 8192:
            raise ValueError("receipt too large")
        return validate_terminal_receipt(data, identity)
    finally:
        os.close(fd)


class ReadOperation:
    def __init__(self, operation_token, account_id, phase, attempt_id, payload_hash, receipt_path=None):
        if not all(isinstance(v, str) and v and len(v) <= 512 for v in (operation_token, account_id, phase, attempt_id, payload_hash)):
            raise ValueError("read identity required")
        self._identity = ReadIdentity(operation_token, account_id, phase, attempt_id, payload_hash)
        if receipt_path is None:
            self._file = tempfile.TemporaryFile(mode="w+b")
        else:
            path = Path(receipt_path).absolute()
            if path.parent.resolve() != path.parent:
                raise ValueError("receipt directory must be canonical")
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            self._file = os.fdopen(fd, "w+b")
            try:
                os.fsync(fd)
                directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            except BaseException:
                self._file.close()
                raise
        self._candidate = None
        self._drained = False
        self._safe = False
        self._invoked = False
        self._adapter_returned = False
        self._launch_uncommitted = None
        self._popen_entered = False
        self._startup_rejection = None
        self._proof_lock = threading.Lock()

    @property
    def identity(self):
        return self._identity

    @property
    def pass_fds(self):
        return (self._file.fileno(),)

    def environment(self, account_id):
        if self._invoked or account_id != self.identity.account_id:
            raise ValueError("read operation reused or account mismatch")
        self._invoked = True
        return {FD_ENV: str(self._file.fileno()), IDENTITY_ENV: json.dumps(self.identity.__dict__, sort_keys=True)}

    def register_uncommitted_launch(self, error, *, route, health):
        from backend.task_admission.store import CollectionLaunchUncommitted
        if (not isinstance(error, CollectionLaunchUncommitted) or self._popen_entered
                or error.task_id != health.run_id or error.token != health.claim_token
                or error.operation_identity.get('operation_token') != self.identity.operation_token
                or error.operation_identity.get('account_id') != self.identity.account_id
                or route.snapshot.account_id != self.identity.account_id):
            return
        self._launch_uncommitted = (error, route.snapshot.operation_id, health.run_id, health.claim_token)

    def confirms_uncommitted_launch(self, error, *, route_id, health):
        return (not self._popen_entered and self._launch_uncommitted ==
                (error, route_id, health.run_id, health.claim_token))

    def register_startup_rejection(self, *, stage, snapshot, health, pid, request):
        """Called only by the two authoritative, pre-side-effect rejection sites."""
        from .crawler_request_authority import process_identity
        health.checkpoint_once(timeout=.2)
        proof = dict(version=1, stage=stage, code='ROUTE_START_EXPIRED',
            identity=self.identity.__dict__, route={key: getattr(snapshot, key) for key in (
                'account_id', 'owner_id', 'operation_id', 'lease_id', 'lease_version',
                'snapshot_digest', 'context_id')},
            execution=dict(run_id=health.run_id, claim_token=health.claim_token),
            child=dict(pid=pid, start_identity=process_identity(pid)),
            request=request, nonce=secrets.token_hex(16))
        validate_startup_rejection(proof, self.identity)
        with self._proof_lock:
            if self._startup_rejection is not None:
                raise RuntimeError('startup rejection already issued')
            self._startup_rejection = proof
        return proof

    def accepts_startup_rejection(self, record):
        with self._proof_lock:
            return (self._startup_rejection is not None
                    and record.get('startup_rejection') == self._startup_rejection)

    def capture_after_drain(self):
        """Only adapter calls this after group/profile stop and final output sync."""
        self._drained = True
        try:
            data = os.pread(self._file.fileno(), 8193, 0)
            if len(data) > 8192:
                return
            record = validate_terminal_receipt(data, self.identity)
            if record['kind'] == 'startup_rejected' and not self.accepts_startup_rejection(record):
                return
            self._candidate = record
        except (OSError, ValueError, TypeError, KeyError):
            return

    def confirm_safe_end(self):
        """Controller calls only after its original Route has safely closed.

        Adapter exit and its finalizers must already have completed. This is an
        evidence latch, not a lease/Route authorization or stopped-FD proof.
        """
        if not self._adapter_returned or not self._drained:
            raise RuntimeError("READ_SAFE_END_UNCONFIRMED")
        self._safe = True

    @property
    def receipt(self):
        return dict(self._candidate) if self._safe and self._candidate else None

    @property
    def failure_evidence(self):
        record = self.receipt
        return FailureEvidence(
            kind=FailureKind(record["kind"]) if record else FailureKind.UNKNOWN_RESULT,
            scope=FaultScope(record["scope"]) if record else FaultScope.UNKNOWN,
            outcome=(Outcome.COMMITTED if record and record["kind"] not in {"unknown_result", "unknown", "sqlite_busy"} else Outcome.UNKNOWN),
            effect=Effect(record["effect"]) if record else Effect.MUTATION,
            source="platform_adapter", code=record["code"] if record else "READ_RESULT_UNKNOWN",
            phase=record["producer_phase"] if record else self.identity.phase, account_id=self.identity.account_id,
            operation_token=self.identity.operation_token,
            receipt_ref=self.identity.operation_token if record else "",
        )


def current_read_operation():
    return _current.get()


@contextmanager
def bind_read_operation(*, operation_token, account_id, phase, attempt_id, payload_hash, receipt_path=None):
    if _current.get() is not None:
        raise RuntimeError("nested read operation")
    operation = ReadOperation(operation_token, account_id, phase, attempt_id, payload_hash, receipt_path)
    token = _current.set(operation)
    try:
        yield operation
    finally:
        _current.reset(token)
        operation._file.close()
