from copy import deepcopy
import pytest
from backend.domain.comment_audit import validate_media_response, confirmed_media_findings


def response():
    return dict(resource_id='image1', judgeable=True, reason='readable', findings=[
        dict(judgeable=True, rule_id='R1', risk_level='high', reason='visible risk', visual_quote='picture text', frame_ids=['f1'])])


def validate(value, **kw):
    return validate_media_response(value, comment_id='c1', resource_id=kw.get('resource', 'image1'),
        frame_ids=kw.get('frames', ['f1', 'f2']), rule_ids={'formal-rule'}, rule_aliases={'R1': 'formal-rule'})


def test_alias_stable_identity_and_distinct_resources():
    a = response()
    first = validate(a)['findings'][0]
    a['findings'][0]['rule_id'] = 'formal-rule'
    assert validate(a)['findings'][0] == first
    a['resource_id'] = 'image2'
    assert validate(a, resource='image2')['findings'][0]['evidence_id'] != first['evidence_id']
    assert first['visual_quote'] == 'picture text'


@pytest.mark.parametrize('field,value', [('rule_id','unknown'), ('risk_level','none'),
    ('frame_ids',['other']), ('frame_ids',[]), ('frame_ids',['f1','f1']), ('reason',''),
    ('visual_quote',None)])
def test_invalid_findings_rejected(field, value):
    a = response(); a['findings'][0][field] = value
    with pytest.raises(ValueError): validate(a)


def test_duplicate_missing_unknown_fields_rejected():
    a = response(); a['findings'].append(deepcopy(a['findings'][0]))
    with pytest.raises(ValueError): validate(a)
    a = response(); del a['judgeable']
    with pytest.raises(ValueError): validate(a)
    a = response(); a['ocr_text'] = 'invented'
    with pytest.raises(ValueError): validate(a)


def test_uncertain_not_safe_and_static_needs_no_frames():
    a = response(); a['judgeable'] = False
    assert validate(a)['audit_status'] == 'failed'
    a['findings'][0]['frame_ids'] = []
    assert validate(a, frames=[])['findings']


def test_successful_child_survives_failed_parent_but_legacy_scalar_does_not():
    comment = dict(comment_id='c1', audit_status='failed', risk_level='high', media_audits=[
        dict(resource_id='image1', audit_status='completed', response=response()),
        dict(resource_id='image2', audit_status='failed')])
    assert len(confirmed_media_findings(comment, resources={'image1':['f1']},
        rule_ids={'formal-rule'}, rule_aliases={'R1':'formal-rule'})) == 1
    del comment['media_audits']
    assert confirmed_media_findings(comment, resources={}, rule_ids={'formal-rule'}) == []


def test_confirmed_finding_survives_unreadable_resource_without_accepting_guesses():
    raw = response(); raw['judgeable'] = False
    comment = dict(comment_id='c1', audit_status='failed', media_audits=[
        dict(resource_id='image1', audit_status='failed', response=raw)])
    findings = confirmed_media_findings(comment, resources={'image1':['f1']},
        rule_ids={'formal-rule'}, rule_aliases={'R1':'formal-rule'})
    assert len(findings) == 1
    assert findings[0]['audit_status'] == 'completed'
    assert validate(raw)['audit_status'] == 'failed'
    raw['findings'][0]['judgeable'] = False
    with pytest.raises(ValueError): validate(raw)
    assert confirmed_media_findings(comment, resources={'image1':['f1']},
        rule_ids={'formal-rule'}, rule_aliases={'R1':'formal-rule'}) == []
