"""Indexed, permission-scoped selection of a monitored account's audit results."""
import json
from datetime import datetime, timedelta, timezone

from .creator_url import account_identity_text, douyin_author_profile_url, douyin_numeric_user_id, douyin_sec_uid


_AUTHOR = "(CASE WHEN json_valid(author_json) THEN author_json END)"
_SEC = f"NULLIF(TRIM(json_extract({_AUTHOR}, '$.sec_uid')), '')"
_USER = f"NULLIF(TRIM(json_extract({_AUTHOR}, '$.user_id')), '')"
_STRONG_ID = f"(CASE WHEN platform = 'dy' THEN {_SEC} ELSE {_USER} END)"
_UNIQUE_ID = f"LOWER(TRIM(json_extract({_AUTHOR}, '$.user_unique_id')))"
_SHORT_ID = f"LOWER(TRIM(json_extract({_AUTHOR}, '$.short_user_id')))"
_PUBLIC_ID = f"""(CASE WHEN {_UNIQUE_ID} NOT IN ('', '0', 'none', 'null', 'undefined')
                       THEN {_UNIQUE_ID} ELSE {_SHORT_ID} END)"""

# Only these older rows need URL parsing; ordinary sec_uid and numeric ID lookups use expression indexes.
_HAS_URL = " OR ".join(
    f"INSTR(LOWER(TRIM(json_extract({_AUTHOR}, '$.{key}'), CHAR(9,10,11,12,13,32))), "
    "'https://www.douyin.com/user/') = 1"
    for key in ("profile_url", "homepage_url", "homepage", "user_url", "url")
)
_URL_FALLBACK = f"""({_HAS_URL}) AND (
    {_SEC} IS NULL OR LENGTH({_SEC}) > 256 OR {_SEC} GLOB '*[^A-Za-z0-9_-]*'
    OR {_SEC} NOT GLOB '*[^0-9]*' OR LOWER({_SEC}) IN ('undefined', 'null', 'none'))"""
_TYPED_NUMBER = f"json_type({_AUTHOR}, '$.user_id') IN ('integer','text')"


def create_indexes(conn):
    conn.execute(f"""CREATE INDEX IF NOT EXISTS idx_audit_results_platform_identity
                     ON audit_results(platform, {_STRONG_ID})""")
    conn.execute(f"""CREATE INDEX IF NOT EXISTS idx_audit_results_douyin_public_id
                     ON audit_results({_PUBLIC_ID}) WHERE platform = 'dy'""")
    conn.execute(f"""CREATE INDEX IF NOT EXISTS idx_audit_results_douyin_numeric_id
                     ON audit_results({_USER}) WHERE platform='dy' AND {_TYPED_NUMBER}""")
    # Replace the preview index which also contained blank and unrelated URLs.
    conn.execute("DROP INDEX IF EXISTS idx_audit_results_douyin_url_fallback")
    conn.execute(f"""CREATE INDEX IF NOT EXISTS idx_audit_results_douyin_official_url_fallback
                     ON audit_results(id) WHERE platform='dy' AND {_URL_FALLBACK}""")


def _audit_epoch(value):
    # upsert_result writes naive local wall time. Imported offset-bearing timestamps
    # already identify an instant, and both representations can occur in one DB.
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (AttributeError, OSError, ValueError, OverflowError):
        return None


def _stored_profile_id(raw_author):
    try:
        author = json.loads(raw_author) if raw_author else None
    except (ValueError, RecursionError):
        return None
    if not isinstance(author, dict):
        return None
    return douyin_author_profile_url(author).rsplit("/", 1)[-1] or None


def _douyin_matches(conn, account, visible, scope):
    author = account.get("author") or {}
    profile = (douyin_sec_uid(account.get("sec_uid"))
               or douyin_author_profile_url(author, account.get("profile_url")).rsplit("/", 1)[-1])
    number = douyin_numeric_user_id(author.get("user_id"))
    handle = account_identity_text(account.get("public_douyin_id")).lower()
    conn.create_function("audit_profile_id", 1, _stored_profile_id, deterministic=True)

    # Alias evidence has the same task visibility as the displayed audit results.
    def candidates(predicate, index_hint=""):
        return f"SELECT id FROM audit_results {index_hint} WHERE platform='dy' AND {predicate} AND {visible}"

    fallback_sql = candidates(f"{_URL_FALLBACK} AND audit_profile_id({_AUTHOR}) = ?",
                              "INDEXED BY idx_audit_results_douyin_official_url_fallback")
    profile_sql = candidates(f"{_STRONG_ID} = ?") + " UNION ALL " + fallback_sql
    number_sql = candidates(f"{_TYPED_NUMBER} AND {_USER} = ?")
    # SQLite exposes JSON true as integer 1. A malformed legacy field cannot prove a public handle.
    public_type = f"""CASE WHEN {_UNIQUE_ID} NOT IN ('', '0', 'none', 'null', 'undefined')
                       THEN json_type({_AUTHOR}, '$.user_unique_id') ELSE json_type({_AUTHOR}, '$.short_user_id') END"""
    public_sql = candidates(f"{_PUBLIC_ID} = ? AND ({public_type}) IN ('integer','text')")

    def profile_params(identity):
        return [identity, *scope, identity, *scope]

    def evidence(candidate_sql, params):
        rows = conn.execute(f"""
            SELECT DISTINCT audit_profile_id({_AUTHOR}),
                   CASE WHEN {_TYPED_NUMBER} THEN {_USER} END
            FROM audit_results WHERE id IN ({candidate_sql})
        """, params)
        profiles, numbers = set(), set()
        for sec, user in rows:
            if sec:
                profiles.add(sec)
            numeric = douyin_numeric_user_id(user)
            if numeric:
                numbers.add(numeric)
        return profiles, numbers

    def agrees(values, expected):
        return len(values) <= 1 and (not expected or not values or expected in values)

    # Cross from a profile to a number (or back) only when the visible association is unambiguous.
    profile_numbers = evidence(profile_sql, profile_params(profile))[1] if profile else set()
    safe = agrees(profile_numbers, number)
    if not number and safe:
        number = next(iter(profile_numbers), "")

    matches, params = [], []
    if number and safe:
        profiles, _ = evidence(number_sql, [number, *scope])
        safe = agrees(profiles, profile)
        if safe:
            if profiles and not profile:
                candidate_profile = next(iter(profiles))
                _, linked_numbers = evidence(profile_sql, profile_params(candidate_profile))
                if agrees(linked_numbers, number):
                    profile = candidate_profile
                else:
                    safe = False
            matches.append(number_sql)
            params.extend([number, *scope])
    if profile:
        matches.append(profile_sql)
        params.extend(profile_params(profile))
    # Public handles can change owners. Conflicting numeric IDs also invalidate a handle-only match.
    if handle and safe:
        profiles, numbers = evidence(public_sql, [handle, *scope])
        use_handle = agrees(profiles, profile) and agrees(numbers, number)
        if use_handle and numbers and not number:
            number_profiles, _ = evidence(number_sql, [next(iter(numbers)), *scope])
            use_handle = agrees(profiles | number_profiles, profile)
        if use_handle and profiles and not profile:
            _, profile_numbers = evidence(profile_sql, profile_params(next(iter(profiles))))
            use_handle = agrees(numbers | profile_numbers, number)
        if use_handle:
            matches.append(public_sql)
            params.extend([handle, *scope])
    return matches, params


def select_outputs(conn, account, visible, scope_params, *, offset, limit, as_of):
    platform = account["platform"]
    author = account.get("author") or {}
    # Resolve aliases and read counts/pages against one consistent visibility and evidence snapshot.
    if not conn.in_transaction:
        conn.execute("BEGIN")
    if platform == "dy":
        matches, params = _douyin_matches(conn, account, visible, scope_params)
    else:
        matches = [f"SELECT id FROM audit_results WHERE platform = ? AND {_STRONG_ID} = ?"]
        params = [platform, account_identity_text(author.get("user_id")) or None]
    # Explicitly saved membership can establish older sources even if a later conflicting
    # profile makes inference by numeric ID ambiguous. Retain job and owner provenance.
    if account.get("id") and conn.execute("""
        SELECT COUNT(*) FROM sqlite_master
        WHERE type='table' AND name IN ('monitored_topic_sources', 'monitored_users')
    """).fetchone()[0] == 2:
        matches.append("""
            SELECT a.id FROM monitored_users m
            JOIN monitored_topic_sources s ON s.monitored_user_id=m.id AND s.owner_user_id=m.owner_user_id
            JOIN audit_results a ON a.id=s.source_result_id AND a.job_id=s.source_job_id AND a.platform=m.platform
            WHERE m.id=? AND m.platform=?
        """)
        params.extend([account["id"], platform])
    matches.append("SELECT id FROM audit_results WHERE id = ?")
    params.append(account.get("source_audit_result_id"))
    as_of = (as_of or datetime.now(timezone.utc)).astimezone(timezone.utc)
    recent = (as_of - timedelta(days=30)).timestamp()
    history = (as_of - timedelta(days=365)).timestamp()
    conn.create_function("audit_epoch", 1, _audit_epoch)

    rows = conn.execute(f"""
        WITH matched_ids AS (
            {" UNION ".join(matches)}
        ), account_rows AS (
            SELECT audit_results.id, LOWER(COALESCE(decision, '')) AS decision,
                   LOWER(COALESCE(risk_level, '')) AS level,
                   audit_epoch(COALESCE(NULLIF(analyzed_at,''), NULLIF(updated_at,''), created_at)) AS stamp
            FROM matched_ids CROSS JOIN audit_results
            WHERE audit_results.id = matched_ids.id AND platform = ? AND {visible}
        ), in_window AS (
            SELECT *, stamp >= ? AS recent,
                   decision <> 'pass' AND level NOT IN ('', 'none', 'safe', 'pass', 'unknown') AS risk
            FROM account_rows WHERE stamp BETWEEN ? AND ?
        ), summary AS (
            SELECT COUNT(*) FILTER (WHERE risk) AS total,
                   COUNT(*) FILTER (WHERE recent AND risk) AS recent_count,
                   COUNT(*) FILTER (WHERE recent AND risk AND TRIM(level) IN ('high','高','高危')) AS high_risk_count,
                   COUNT(*) FILTER (WHERE recent AND risk AND TRIM(level) IN ('medium','mid','中','中危')) AS medium_risk_count,
                   COUNT(*) FILTER (WHERE recent AND (TRIM(decision) = 'review' OR TRIM(level) IN ('review','pending'))) AS pending_review_count
            FROM in_window
        ), latest AS (
            SELECT id FROM in_window WHERE recent AND risk ORDER BY stamp DESC, id DESC LIMIT 1
        ), page AS (
            SELECT id, stamp FROM in_window WHERE risk ORDER BY stamp DESC, id DESC LIMIT ? OFFSET ?
        ), requested AS (
            SELECT id FROM page UNION SELECT id FROM latest
        )
        SELECT summary.*, page.id AS page_id, (requested.id IN latest) AS is_latest, audit_results.*
        FROM summary LEFT JOIN requested ON 1=1 LEFT JOIN page ON requested.id=page.id
        LEFT JOIN audit_results ON audit_results.id=requested.id
        ORDER BY page.stamp DESC, page.id DESC
    """, [*params, platform, *scope_params, recent, history, as_of.timestamp(), limit, offset]).fetchall()
    return as_of, rows
