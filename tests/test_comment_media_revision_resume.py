"""A deployment must not erase prior, source-bound attachment judgments."""
from hashlib import sha256
from types import SimpleNamespace

from PIL import Image
import pytest

from backend.audit_agent import comment_media_execution as execution
from backend.audit_agent.models import AuditSubject
from backend.domain.comment_audit import validate_media_response


PREVIOUS_REVISION = 'comment-visual-time-nine-v1'


@pytest.fixture(params=[True, False], ids=['completed-risk', 'partial-risk'])
def previous_receipt(tmp_path, monkeypatch, request):
    source = tmp_path / 'source.png'
    Image.new('RGB', (20, 20), 'red').save(source)
    resource = dict(comment_id='c', source_text='', resource_id='r', status='completed',
                    local_path=str(source), sha256=sha256(source.read_bytes()).hexdigest())
    subject = AuditSubject('dy', 'post', '', 'title', 'desc', {}, [], [], [])
    subject.comment_media_manifest = dict(identity={'post': 'post'}, resources=[resource])
    config = dict(decode_revision=PREVIOUS_REVISION, max_seconds=90, max_requests=2,
                  rule_ids=['rule.a'], decode_budget=dict(max_bytes=10000, max_pixels=10000,
                  max_total_pixels=50000, max_frames=100, max_seconds=5, max_output_bytes=10000))
    comment = dict(comment_id='c', content='')
    text = dict(audit_status='completed', audit_source='local_empty')
    kwargs = dict(subject=subject, root=tmp_path, profile={'comment_media_config': config},
                  media_summary='', check_active=lambda: None)
    original_prepare = execution.prepare_comment_media

    def previous_prepare(*args, **kw):
        # PNG preparation is unchanged between the two policies. Stamp the
        # persisted receipt as produced before HEIC support was deployed.
        return {**original_prepare(*args, **kw), 'revision': PREVIOUS_REVISION}

    def audit(prepared, **kw):
        kw['before_request'](1)
        response = dict(resource_id='r', judgeable=request.param, reason='partly clear', findings=[
            dict(rule_id='rule.a', risk_level='high', reason='confirmed visual risk',
                 visual_quote='', frame_ids=[], judgeable=True)])
        result = validate_media_response(response, comment_id='c', resource_id='r', frame_ids=[], rule_ids={'rule.a'})
        return {**result, 'response': response, 'attempts_used': 1}

    with monkeypatch.context() as prior:
        prior.setattr(execution, 'REVISION', PREVIOUS_REVISION)
        prior.setattr(execution, 'prepare_comment_media', previous_prepare)
        prior.setattr(execution, 'audit_comment_media', audit)
        expected = execution.execute_comment_media(comment, text, **kwargs)
    receipts = list((tmp_path / 'comment_media_receipts').glob('*.json'))
    assert len(receipts) == 1 and expected['risk_level'] == 'high'
    assert len(expected['findings']) == 1

    def forbidden(*args, **kwargs):
        pytest.fail('resuming an old receipt must not decode or call the model')
    monkeypatch.setattr(execution, 'prepare_comment_media', forbidden)
    monkeypatch.setattr(execution, 'audit_comment_media', forbidden)
    return SimpleNamespace(source=source, resource=resource, subject=subject, config=config,
                           comment=comment, text=text, kwargs=kwargs, expected=expected,
                           path=receipts[0], saved=receipts[0].read_bytes())


def test_deployment_preserves_previous_completed_and_partial_risk(previous_receipt):
    case = previous_receipt
    actual = execution.execute_comment_media(case.comment, case.text, **case.kwargs)
    assert actual == case.expected
    assert actual['media_audits'][0]['revision'] == PREVIOUS_REVISION
    assert case.path.read_bytes() == case.saved


@pytest.mark.parametrize('change', ['source', 'rules', 'context', 'missing', 'future'])
def test_previous_receipt_requires_original_source_and_binding(previous_receipt, change):
    case = previous_receipt
    if change == 'source':
        case.source.write_bytes(b'changed')
    elif change == 'rules':
        case.config['rule_ids'] = ['rule.b']
    elif change == 'context':
        case.subject.title = 'different context'
    elif change == 'missing':
        case.path.unlink()
    else:
        case.config['decode_revision'] = 'unsupported-future-revision'
    actual = execution.execute_comment_media(case.comment, case.text, **case.kwargs)
    assert actual['audit_status'] == 'failed'
    assert not actual['findings']
    reason = actual['media_audits'][0]['reason']
    assert reason == ('source_hash_mismatch' if change == 'source' else 'decode_revision_mismatch')


def test_previous_receipt_still_honors_cancellation(previous_receipt):
    case = previous_receipt
    def cancel():
        raise InterruptedError('cancelled')
    with pytest.raises(InterruptedError):
        execution.execute_comment_media(case.comment, case.text,
            **{**case.kwargs, 'check_active': cancel})
    assert case.path.read_bytes() == case.saved
