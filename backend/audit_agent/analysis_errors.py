"""Failures at explicit local audit persistence boundaries (never provider retries)."""
from contextlib import contextmanager

from backend.investigation_creation.execution_health import RunFenceBusy


class AnalysisPersistenceError(RuntimeError):
    """Required audit evidence could not be persisted; stop for reconciliation."""


@contextmanager
def audit_storage_write():
    """Use only around local file publication and its Run fence, never providers."""
    try:
        yield
    except InterruptedError:
        raise
    except (OSError, RunFenceBusy) as exc:
        raise AnalysisPersistenceError("audit evidence could not be persisted") from exc
