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


def test_partial_media_survives_normal_frozen_report_and_hermes(tmp_path):
    from hashlib import sha256
    from report_collection_fixtures import publish
    from hermes_m0.real_report_repository import PublishedReportRepository
    raw = {'comment_id':'c','content':'risk','sec_uid':'commenter','nickname':'sample','create_time':1788825600}
    comment = merge_comment_media(raw, {'audit_status':'completed','risk_level':'high','rule_id':'r1','risk_basis':'confirmed text'},
        [{'audit_status':'failed','resource_id':'m'}], rule_ids={'r1'})
    published = publish(tmp_path/'report','media',[comment],[], '1', [])
    assert published.store.get_version(published.version)['status'] == 'published'
    from backend.hermes_runtime.report_snapshot import published_report_snapshot
    path, digest = published_report_snapshot(published.db, ledger_path=tmp_path/'ledger.sqlite3', session_id='media',
        identities=(published.version, published.content_hash, published.snapshot_hash))
    repo = PublishedReportRepository.load(path, report_version_id=published.version,
        expected_database_sha256=digest,
        expected_content_hash=published.content_hash, expected_snapshot_hash=published.snapshot_hash)
    post = repo.ordered_posts()[0]
    findings = repo.risk_comments_for_post(post.id)
    assert len(findings) == 1
    assert findings[0].audit_status == 'failed'
    assert findings[0].confirmed_findings[0]['rule_id'] == 'r1'
    assert findings[0].coverage_summary['failed_media'] == 1
