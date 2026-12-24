"""Failures at explicit local audit persistence boundaries (never provider retries)."""
from contextlib import contextmanager
import sqlite3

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
    except (OSError, sqlite3.Error) as exc:
        # Worker persists str(error), not the in-memory cause chain. Keep only
        # fixed categories and native numeric codes, never paths or messages.
        category = ('run_fence_busy' if isinstance(exc, RunFenceBusy) else
                    'sqlite' if isinstance(exc, sqlite3.Error) else 'filesystem')
        diagnostic = [f'cause={category}']
        for name in ('errno', 'sqlite_errorcode'):
            value = getattr(exc, name, None)
            if type(value) is int:
                diagnostic.append(f'{name}={value}')
        raise AnalysisPersistenceError(
            "audit evidence could not be persisted (" + ', '.join(diagnostic) + ")"
        ) from exc
