from backend.domain.comment_audit import merge_comment_media, confirmed_comment_findings, CONTRACT_VERSION
from backend.reporting.comment_statistics import snapshot_comment_coverage


def test_partial_media_keeps_text_risk_without_completing_parent():
    comment = merge_comment_media({'comment_id':'c', 'content':'risk'},
        {'audit_status':'completed','risk_level':'high','rule_id':'r','risk_basis':'basis'},
        [{'audit_status':'failed','resource_id':'m'}], rule_ids={'r'})
    assert comment['audit_status'] == 'failed'
    assert len(confirmed_comment_findings(comment)) == 1
    coverage = snapshot_comment_coverage([{'comments':[comment], 'raw_content_payload':{'comments':[comment]}}])
    assert coverage['total'] == coverage['failed'] == coverage['incomplete_with_confirmed_risk'] == 1
    assert coverage['completed'] == coverage['risk'] == 0


def test_pure_image_is_not_local_empty_and_sampled_scope_survives():
    comment = merge_comment_media({'comment_id':'c','content':''},
        {'audit_source':'local_empty','audit_status':'completed','risk_level':'none'},
        [{'contract_version':CONTRACT_VERSION,'resource_id':'m','audit_status':'completed','coverage':'sampled','findings':[]}], rule_ids={'r'})
    assert comment['audit_source'] != 'local_empty'
    coverage = snapshot_comment_coverage([{'comments':[comment]}])
    assert coverage['completed'] == coverage['no_risk'] == coverage['sampled_comments'] == 1


def test_legacy_failed_high_never_becomes_confirmed():
    assert confirmed_comment_findings({'comment_id':'c','audit_status':'failed','risk_level':'high'}) == []


def test_ingestion_retains_partial_confirmed_risk():
    from backend.audit_agent.ingestion import AuditResultStore
    comment = merge_comment_media({'comment_id':'c', 'content':'risk'},
        {'audit_status':'completed','risk_level':'high','rule_id':'r','risk_basis':'basis'},
        [{'audit_status':'failed','resource_id':'m'}], rule_ids={'r'})
    assert AuditResultStore._comment_risk_level(comment) == 'high'
    assert AuditResultStore._comment_risk_level({'audit_status':'failed','risk_level':'high'}) == ''
