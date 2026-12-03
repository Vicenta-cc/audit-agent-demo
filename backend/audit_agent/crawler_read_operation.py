"""Opt-in terminal READ receipt; no retry policy or account mutation."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import json
import os
import tempfile
import stat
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


def validate_terminal_receipt(data, identity):
    """Validate producer evidence only; this does not prove process/Route drain."""
    record = json.loads(data)
    if set(record) != {"version", "identity", "status", "kind", "scope", "code", "cleanup_complete", "producer_phase", "internal_startup_retries", "effect"}:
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

    def capture_after_drain(self):
        """Only adapter calls this after group/profile stop and final output sync."""
        self._drained = True
        try:
            data = os.pread(self._file.fileno(), 8193, 0)
            if len(data) > 8192:
                return
            record = validate_terminal_receipt(data, self.identity)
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
