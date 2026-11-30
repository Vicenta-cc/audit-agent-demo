import json
import os
import subprocess
import sys

import pytest

from backend.audit_agent.crawler_read_operation import bind_read_operation, CrawlerReadError
from backend.audit_agent.collection_recovery import FailureKind, Outcome, Effect


def bound():
    return bind_read_operation(operation_token="intent-1", attempt_id="attempt-1", payload_hash="hash-1", account_id="account-A", phase="search")


def child(operation, code="publish(None, cleanup_complete=True)"):
    env = dict(os.environ, **operation.environment("account-A"))
    result = subprocess.run([sys.executable, "-c", "from tools.read_result import *; " + code], env=env,
                            pass_fds=operation.pass_fds, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("producer,kind", [
    ("publish(None, cleanup_complete=True)", FailureKind.EMPTY),
    ("publish(AuthenticationRejected(), cleanup_complete=True)", FailureKind.AUTH_INVALID),
    ("publish(RuntimeError('ACCOUNT_AUTH_INVALID'), cleanup_complete=True)", FailureKind.UNKNOWN_RESULT),
])
def test_child_receipt_not_accepted_until_drain_and_route_close(producer, kind):
    with bound() as operation:
        child(operation, producer)
        assert operation.receipt is None
        with pytest.raises(RuntimeError):
            operation.confirm_safe_end()
        operation.capture_after_drain()
        assert operation.receipt is None
        operation._adapter_returned = True
        operation.confirm_safe_end()
        assert operation.failure_evidence.kind == kind
        assert operation.failure_evidence.source == "platform_adapter"
        assert operation.failure_evidence.account_id == "account-A"
        if kind == FailureKind.UNKNOWN_RESULT:
            assert operation.failure_evidence.effect == Effect.MUTATION
            assert operation.failure_evidence.outcome == Outcome.UNKNOWN


@pytest.mark.parametrize("fault", ["missing", "mismatch", "cleanup", "malformed"])
def test_ambiguous_receipt_stays_unknown_after_safe_close(fault):
    with bound() as operation:
        if fault != "missing":
            child(operation, "publish(None, cleanup_complete=" + str(fault != "cleanup") + ")")
        if fault == "mismatch":
            value=json.loads(os.pread(operation.pass_fds[0],8192,0))
            value["identity"]["account_id"]="account-B"
            os.ftruncate(operation.pass_fds[0],0)
            os.pwrite(operation.pass_fds[0],json.dumps(value).encode(),0)
        if fault == "malformed":
            os.pwrite(operation.pass_fds[0], b"{broken", 0)
        operation.capture_after_drain()
        operation._adapter_returned=True
        operation.confirm_safe_end()
        assert operation.receipt is None
        assert operation.failure_evidence.outcome == Outcome.UNKNOWN


def test_identity_single_invocation_and_unknown_close():
    with bound() as operation:
        with pytest.raises(ValueError):
            operation.environment("account-B")
        child(operation)
        with pytest.raises(ValueError):
            operation.environment("account-A")
        operation.capture_after_drain()
        with pytest.raises(RuntimeError):
            operation.confirm_safe_end()
        assert CrawlerReadError(operation).failure_evidence.kind == FailureKind.UNKNOWN_RESULT


from tests.test_crawler_adapter_output_handoff import handoff
from backend.audit_agent.crawler_adapter import MediaCrawlerAdapter


@pytest.mark.parametrize("mode,producer,expected", [
    ("descendant", "publish(None, cleanup_complete=True)", "success"),
    ("nonzero", "publish(None, cleanup_complete=True)", None),
    ("normal", "publish(AuthenticationRejected(), cleanup_complete=True)", "failed"),
    ("normal", "pass", None),
    ("normal", "publish(None, cleanup_complete=False)", None),
])
def test_real_adapter_after_descendant_drain_and_final_sync(handoff, monkeypatch, mode, producer, expected):
    item=handoff
    # This suite isolates receipt/drain with real processes; admission launch
    # authority is exercised separately in test_collection_spawn_fence.py.
    monkeypatch.setattr("backend.task_admission.execution.launch_crawler", subprocess.Popen)
    worker=item.tmp_path / "worker.py"
    source=worker.read_text().replace("os._exit(7 if", "from tools.read_result import publish, AuthenticationRejected\n"+producer+"\nos._exit(7 if")
    worker.write_text(source)
    adapter=MediaCrawlerAdapter()
    monkeypatch.setattr(adapter,"_run_command_impl",lambda: item.run(mode))
    with bind_read_operation(operation_token="intent",attempt_id="attempt",payload_hash="hash",account_id=item.bundle.snapshot.account_id,phase="search") as operation:
        if expected == "success":
            adapter._run_command()
        else:
            with pytest.raises(CrawlerReadError):
                adapter._run_command()
        assert operation.receipt is None
        assert "final" in item.events
        assert item.events.index("drain") < item.events.index("final")
        assert item.bundle.close() is True
        operation.confirm_safe_end()
        assert (operation.receipt or {}).get("status") == expected
        if mode == "descendant":
            assert (item.control / "descendant.drained").read_text() == "terminated"


def test_adapter_finalizer_failure_prevents_confirmation(monkeypatch):
    adapter=MediaCrawlerAdapter()
    with bound() as operation:
        child(operation,"publish(AuthenticationRejected(), cleanup_complete=True)")
        def fail_close():
            operation.capture_after_drain()
            try:
                raise CrawlerReadError(operation)
            finally:
                raise RuntimeError("close unresolved")
        monkeypatch.setattr(adapter,"_run_command_impl",fail_close)
        with pytest.raises(RuntimeError,match="close unresolved"):
            adapter._run_command()
        with pytest.raises(RuntimeError,match="READ_SAFE_END_UNCONFIRMED"):
            operation.confirm_safe_end()
        assert operation.failure_evidence.outcome == Outcome.UNKNOWN


def test_durable_receipt_survives_parent_abrupt_exit(tmp_path):
    from backend.audit_agent.crawler_read_operation import ReadIdentity, read_terminal_receipt
    path=tmp_path/'terminal.json'
    script='''import os,sys
from backend.audit_agent.crawler_read_operation import bind_read_operation
from tools.read_result import publish
with bind_read_operation(operation_token="intent",account_id="A",phase="search",attempt_id="attempt",payload_hash="hash",receipt_path=sys.argv[1]) as op:
    os.environ.update(op.environment("A"))
    publish(None,cleanup_complete=True)
    os._exit(0)
'''
    result=subprocess.run([sys.executable,'-c',script,str(path)],capture_output=True,text=True)
    assert result.returncode==0,result.stderr
    assert path.stat().st_mode & 0o777==0o600
    assert read_terminal_receipt(path,ReadIdentity('intent','A','search','attempt','hash'))['status']=='success'
    with pytest.raises(FileExistsError):
        with bind_read_operation(operation_token='intent',account_id='A',phase='search',attempt_id='attempt',payload_hash='hash',receipt_path=path):
            pass


def test_durable_receipt_refuses_symlink(tmp_path):
    path=tmp_path/'terminal.json';target=tmp_path/'other';target.write_text('preserve');path.symlink_to(target)
    with pytest.raises(OSError):
        with bind_read_operation(operation_token='intent',account_id='A',phase='search',attempt_id='attempt',payload_hash='hash',receipt_path=path):
            pass
    assert target.read_text()=='preserve'
