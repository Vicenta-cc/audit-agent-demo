import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from fastapi import Header, BackgroundTasks, Depends, FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .api.investigation import create_investigation_router
from .api.attachments import create_attachment_router
from .api.historical_reports import create_historical_report_router
from .api.investigation_conversation import create_investigation_conversation_router
from .api.investigation_creation import create_investigation_creation_router
from .api.investigation_execution import InvestigationTurnExecutor
from .api.reporting import create_reporting_router
from .rulesets.api import create_ruleset_router
from .rulesets.errors import RuleSetRevisionNotFoundError, RuleSetNotFoundError
from .rulesets.service import RuleSetService
from .rulesets.store import RuleSetStore
from .audit_agent.audit_policy_store import (
    AuditPolicyLibraryReferenceConflictError,
    AuditPolicyRevisionConflictError,
    AuditPolicyStore,
    TaskAuditConfigRevisionStore,
)
from .audit_agent.config import settings
from .audit_agent.search_terms_cap import cap_search_terms, search_terms_max
from .audit_agent.requests import CrawlRequest, crawl_request_from_job
from .audit_agent.crawler_route import CollectionRouteError
from .audit_agent.crawler_account_store import account_is_cooling_down, crawler_account_store
from .audit_agent.creator_url import (
    CreatorUrlValidationError,
    resolve_creator_url as resolve_creator_url_contract,
    validate_creator_url as validate_creator_url_contract,
)
from .audit_agent.crawler_login_manager import crawler_account_login_manager
from .audit_agent.crawler_login_v2_manager import CrawlerLoginV2Manager, LoginV2Error
from .audit_agent.crawler_login_v2_api import create_login_v2_router, fail as login_v2_http_error
from .audit_agent.runtime_boundary import runtime_data_directory_error
from .audit_agent.crawler_adapter import SUPPORTED_PLATFORMS, MediaCrawlerAdapter
from .audit_agent.evidence_groups import build_evidence_groups
from .audit_agent.ingestion import AuditResultStore, IngestionStore
from .audit_agent.job_store import JobStore, job_store
from .audit_agent.job_state import (
    RECOVERABLE_CRAWL_FAILURE_CODES,
    available_job_actions,
    failure_from_job,
)
from .audit_agent.lexicon_store import (
    LexiconCategoryReferenceConflictError,
    LexiconStore,
)
from .audit_agent.pipeline import AuditPipeline, AUDIO_FILE_SIGNATURES, AUDIO_URL_EXTENSIONS
from .audit_agent.rule_compiler import (
    DEFAULT_CAPABILITIES,
    DEFAULT_THRESHOLDS,
    IMPORTANCE_SCORES,
    TEMPLATE_IMPORTANCE,
    compile_rule_profile,
    normalize_capabilities,
    normalize_library_ids,
)
from .investigation_creation.contracts import RunStatus
from .reporting.store import ReportStore
from .reporting.runtime import R31ReportRuntime
from .hermes_runtime.service import HermesInvestigationAgentService
from .hermes_runtime.turn_process import TurnProcessRunner
from .historical_reports import (
    HISTORICAL_REPORT_SPECS,
    HistoricalReportDemoService,
    HistoricalReportWorkspaceStore,
)
from .investigation_creation.adapters import (
    InvestigationConfigurationResolver,
    InvestigationRunProjector,
)
from .investigation_creation.service import InvestigationCreationService
from .investigation_creation.conversation import InvestigationCreationConversationService
from .investigation_creation.fake_runtime import (
    FakeInvestigationRunProjector,
    FakePublishedReportHermesAgent,
)
from .investigation_creation.resources import InvestigationResourceService
from .investigation_creation.tools import (
    InvestigationCreationToolService,
    configure_hermes_investigation_creation_tools,
)
from .investigation_creation.store import InvestigationCreationStore
from .task_admission.store import AdmissionError
from .investigation_creation.principal import (
    LocalPrincipalProvider,
    Principal,
    RequestPrincipalProvider,
)
from .application_auth.api import create_auth_router
from .application_auth.middleware import ApplicationAuthMiddleware
from .application_auth.service import ApplicationAuthService
from .application_auth.store import AuthStore, AuthorizationError


ROOT = Path(__file__).resolve().parents[1]
FRONTEND_DIR = ROOT / "frontend"
FRONTEND_SAAS_DIR = ROOT / "frontend-saas"
FRONTEND_V2_DIST_DIR = ROOT / "frontend-v2" / "dist"

app = FastAPI(title="XHS Audit Agent Demo")
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_allow_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")
app.mount("/saas-static", StaticFiles(directory=str(FRONTEND_SAAS_DIR)), name="saas-static")
app.mount(
    "/saas-v2/assets",
    StaticFiles(directory=str(FRONTEND_V2_DIST_DIR / "assets"), check_dir=False),
    name="saas-v2-assets",
)
ingestion_store = IngestionStore()
audit_result_store = AuditResultStore()
lexicon_store = LexiconStore()
auth_store = AuthStore(
    settings.app_auth_db,
    default_validity_days=settings.app_account_validity_days,
    activation_mode=settings.app_account_activation_mode,
)
auth_service = ApplicationAuthService(auth_store)
if settings.app_auth_mode == "required":
    app.add_middleware(
        ApplicationAuthMiddleware,
        store=auth_store,
        cookie_name=settings.app_auth_cookie_name,
    )
    principal_provider = RequestPrincipalProvider()
else:
    principal_provider = LocalPrincipalProvider()
app.include_router(
    create_auth_router(
        auth_service,
        principal_provider=principal_provider,
        cookie_name=settings.app_auth_cookie_name,
        cookie_secure=settings.app_auth_cookie_secure,
        cookie_samesite=settings.app_auth_cookie_samesite,
    )
)


def _authz_enabled() -> bool:
    return settings.app_auth_mode == "required"


@app.get("/api/auth/config")
def application_auth_config(response: Response):
    response.headers["Cache-Control"] = "no-store"
    return {"enabled": _authz_enabled()}


def _require_admin(principal: Principal) -> None:
    if not _authz_enabled():
        return
    try:
        auth_service.require_admin(principal)
    except AuthorizationError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


def _job_list_scope(principal: Principal) -> tuple[str | None, tuple[str, ...]]:
    if not _authz_enabled() or principal.is_admin:
        return None, ()
    return (
        principal.id,
        tuple(auth_store.granted_resource_ids(principal.id, "job", "read")),
    )


def _require_job(job_id: str, principal: Principal, *, permission: str = "read") -> dict:
    job = job_store.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if _authz_enabled():
        try:
            auth_service.require_owned_resource(
                principal,
                owner_user_id=str(job.get("owner_user_id") or ""),
                resource_type="job",
                resource_id=job_id,
                permission=permission,
            )
        except AuthorizationError as exc:
            raise HTTPException(status_code=404, detail="Job not found") from exc
    return job


def _require_crawler_account(
    account_id: str, principal: Principal, *, permission: str
) -> dict:
    account = crawler_account_store.get(account_id)
    allowed = (
        not _authz_enabled()
        or (
            _can_use_crawler_account(principal, account)
            if permission == "use"
            else _can_manage_crawler_account(principal, account)
        )
    )
    if account is None or not allowed:
        raise HTTPException(status_code=404, detail="Crawler account not found")
    return account


def _can_use_crawler_account(principal: Principal, account: dict | None) -> bool:
    if account is None:
        return False
    if str(account.get("access_scope") or "private") == "public":
        return True
    return auth_service.can_use_crawler_account(principal, str(account["id"]))


def _can_manage_crawler_account(principal: Principal, account: dict | None) -> bool:
    if account is None:
        return False
    if str(account.get("access_scope") or "private") == "public":
        return principal.is_admin
    return auth_service.can_manage_crawler_account(principal, str(account["id"]))


def _can_use_crawler_account_id(principal: Principal, account_id: str) -> bool:
    return _can_use_crawler_account(principal, crawler_account_store.get(account_id))


def _crawler_account_public_view(account: dict, principal: Principal) -> dict:
    item = auth_service.public_crawler_account(account)
    item["access_scope"] = str(account.get("access_scope") or "private")
    item["can_manage"] = not _authz_enabled() or _can_manage_crawler_account(
        principal, account
    )
    reason = _crawler_account_collection_block_reason(account, principal)
    item["collection_ready"] = not reason
    item["collection_block_reason"] = reason
    if settings.crawler_safety_enabled and account.get("route_mode") == "direct_degraded":
        item["needs_proxy_login_validation"] = False
    return item


def _crawler_account_collection_block_reason(account: dict, principal: Principal) -> str:
    """Read routing eligibility without credentials, network probes or leases."""
    import time
    if account.get("status") != "active" or not account.get("has_auth_state"):
        return "ACCOUNT_LOGIN_REQUIRED"
    if account_is_cooling_down(account):
        return "ACCOUNT_COOLDOWN"
    if account["platform"] == "dy":
        if settings.crawler_browser_maintenance:
            return "ACCOUNT_ROUTE_BLOCKED"
        if (account.get("profile_engine") != "camoufox" or not account.get("profile_generation")
                or account.get("auth_source_generation") != account.get("profile_generation")):
            return "ACCOUNT_LOGIN_REQUIRED"
        with crawler_account_store._connect() as conn:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='crawler_browser_migrations'").fetchone():
                pending = conn.execute("SELECT phase FROM crawler_browser_migrations WHERE account_id=?", (account["id"],)).fetchone()
                if pending and pending[0] != "COMMITTED":
                    return "ACCOUNT_LOGIN_REQUIRED"
    safety = settings.crawler_safety_enabled and account["platform"] == "dy"
    if safety:
        if account.get("route_state", "active") != "active":
            return {"manual_required": "ACCOUNT_MANUAL_REQUIRED", "recovery_check": "ACCOUNT_RECOVERY_CHECK",
                    "challenge_paused": "ACCOUNT_CHALLENGE_PAUSED"}.get(account.get("route_state"), "ACCOUNT_ROUTE_BLOCKED")
        if account.get("paused_until") and account["paused_until"] > time.time():
            return "ACCOUNT_PAUSED"
        if account.get("route_mode") == "direct_degraded":
            if not settings.crawler_direct_degrade_enabled:
                return "PROXY_UNAVAILABLE"
            direct=crawler_account_store.get_direct_route(account["id"])
            if not direct or account.get("validated_direct_generation",0)!=direct["shared_exit_generation"]:
                return "LOGIN_REVALIDATION_REQUIRED"
            return "" if crawler_account_store.get_direct_route(account["id"]) else "SHARED_EXIT_UNAVAILABLE"
    proxy_id = account.get("proxy_id")
    required = bool(account.get("proxy_required") or proxy_id)
    if not required:
        return ""
    if not proxy_id:
        return "PROXY_CONFIGURATION_REQUIRED"
    if not settings.crawler_proxy_enabled or not _can_use_crawler_proxy(principal, proxy_id):
        return "PROXY_UNAVAILABLE"
    with crawler_account_store._connect() as conn:
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name='proxy_resources' AND type='table'").fetchone()
        resource = conn.execute("SELECT * FROM proxy_resources WHERE id=?", (proxy_id,)).fetchone() if exists else None
        now = time.time()
        if (not resource or resource["platform"] != account["platform"]
                or resource["status"] != "active" or resource["stop_reason"]
                or resource["expires_at"] is None or resource["expires_at"] <= now
                or resource["cooldown_until"] is not None and resource["cooldown_until"] > now):
            return "PROXY_UNAVAILABLE"
        if (account.get("validated_proxy_binding_revision") != account.get("binding_revision")
                or account.get("validated_proxy_config_revision") != resource["config_revision"]):
            return "PROXY_LOGIN_VALIDATION_REQUIRED"
        if safety and (resource["paused_until"] is not None and resource["paused_until"] > now
                or resource["observed_exit_at"] is None
                or not 0 <= now - resource["observed_exit_at"] <= settings.crawler_exit_observation_ttl
                or not crawler_account_store._exit_allowed(conn, resource["shared_exit_key"], resource["shared_exit_generation"])):
            # Only expired, otherwise eligible routes can be refreshed at dispatch.
            # Listing accounts must remain a pure read and must not clear protection.
            row = conn.execute("SELECT * FROM crawler_accounts WHERE id=?", (account["id"],)).fetchone()
            if row and crawler_account_store._stale_route_candidate(conn, row) is not None:
                return "EXIT_OBSERVATION_STALE"
            return "SHARED_EXIT_UNAVAILABLE"
    return ""


def _default_crawler_proxy_pool(principal: Principal) -> tuple[str, ...]:
    if settings.crawler_safety_enabled:
        ids = settings.crawler_proxy_pool_ids
        if not ids:
            with crawler_account_store._connect() as conn:
                exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name='proxy_resources' AND type='table'").fetchone()
                ids = tuple(row[0] for row in conn.execute("SELECT id FROM proxy_resources WHERE platform='dy' AND status='active'")) if exists else ()
    else:
        ids = (settings.crawler_proxy_default_id,) if settings.crawler_proxy_default_id else ()
    return tuple(proxy_id for proxy_id in ids if _can_use_crawler_proxy(principal, proxy_id))


def _authorized_crawler_accounts(principal: Principal) -> list[dict]:
    accounts = crawler_account_store.list()
    if _authz_enabled():
        accounts = [
            item
            for item in accounts
            if _can_use_crawler_account(principal, item)
        ]
    accounts.sort(
        key=lambda item: str(item.get("access_scope") or "private") != "public"
    )
    return [_crawler_account_public_view(item, principal) for item in accounts]


def _authorized_available_crawler_accounts(
    principal: Principal, platform: str, *, allow_stale: bool = False
) -> list[dict]:
    accounts = crawler_account_store.available_accounts(platform)
    if allow_stale:
        accounts = list({a["id"]: a for a in accounts + crawler_account_store.stale_route_candidates(platform)}.values())
    if _authz_enabled():
        accounts = [
            item
            for item in accounts
            if _can_use_crawler_account(principal, item)
        ]
    return accounts


def _available_crawler_accounts_for_job(job: dict) -> list[dict]:
    platform = str(job.get("platform") or "")
    accounts = list({a["id"]: a for a in crawler_account_store.available_accounts(platform)
        + crawler_account_store.stale_route_candidates(platform)}.values())
    if not _authz_enabled():
        return accounts
    owner_user_id = str(job.get("owner_user_id") or "").strip()
    authorized_ids = auth_store.owned_crawler_account_ids(owner_user_id) if owner_user_id else frozenset()
    return [
        item
        for item in accounts
        if str(item.get("access_scope") or "private") == "public"
        or str(item.get("id") or "") in authorized_ids
    ]


def _require_result(
    result_id: int, principal: Principal, *, permission: str = "read"
) -> dict:
    item = audit_result_store.get_result(result_id)
    if not item:
        raise HTTPException(status_code=404, detail="Audit result not found")
    _require_job(str(item.get("job_id") or ""), principal, permission=permission)
    return item
ruleset_store = RuleSetStore()
ruleset_service = RuleSetService(ruleset_store)
audit_policy_store = AuditPolicyStore()
audit_config_revision_store = TaskAuditConfigRevisionStore()
report_store = ReportStore()
r31_report_runtime = R31ReportRuntime(report_store)
investigation_creation_store = InvestigationCreationStore(
    account_db=crawler_account_store.db_path
)


def _authorized_m3_peer_report_versions(session, anchor: str) -> tuple[str, ...]:
    prefix = "m3-run:"
    if not str(anchor or "").startswith(prefix):
        return ()
    return investigation_creation_store.authorized_published_report_version_ids(
        run_id=str(anchor)[len(prefix):],
        current_report_version_id=session.report_version_id,
    )


investigation_agent_service = (
    HermesInvestigationAgentService(
        agent_factory=FakePublishedReportHermesAgent,
        bind_runtime=False,
        authorized_report_version_ids=tuple(
            item.report_version_id for item in HISTORICAL_REPORT_SPECS
            if item.workspace_id in {"historical-report-a", "historical-report-b", "historical-report-c"}
        ),
        authorized_context_anchor_prefixes=("historical-report:",),
        authorized_report_version_resolver=_authorized_m3_peer_report_versions,
    )
    if settings.hermes_creation_fake_runtime
    else HermesInvestigationAgentService(
        authorized_report_version_ids=tuple(
            item.report_version_id for item in HISTORICAL_REPORT_SPECS
            if item.workspace_id in {"historical-report-a", "historical-report-b", "historical-report-c"}
        ),
        authorized_context_anchor_prefixes=("historical-report:",),
        authorized_report_version_resolver=_authorized_m3_peer_report_versions,
    )
)
investigation_configuration_resolver = InvestigationConfigurationResolver(
    lexicon_store=lexicon_store,
    policy_store=audit_policy_store,
    crawler_account_store=crawler_account_store,
    ruleset_service=ruleset_service,
    principal_provider=principal_provider,
    crawler_account_authorizer=(
        _can_use_crawler_account_id if _authz_enabled() else None
    ),
)
investigation_resource_service = InvestigationResourceService(
    lexicon_store=lexicon_store,
    ruleset_service=ruleset_service,
    configuration_resolver=investigation_configuration_resolver,
    crawler_account_authorizer=(
        _can_use_crawler_account_id if _authz_enabled() else None
    ),
)
investigation_run_projector = (
    FakeInvestigationRunProjector(
        report_store=report_store,
        report_agent_service=investigation_agent_service,
        stage_seconds=settings.hermes_creation_fake_stage_seconds,
    )
    if settings.hermes_creation_fake_runtime
    else InvestigationRunProjector(
        job_store=job_store,
        ingestion_store=ingestion_store,
        report_store=report_store,
        crawler_account_store=crawler_account_store,
        admission_store=investigation_creation_store.admission,
    )
)
investigation_creation_service = InvestigationCreationService(
    investigation_creation_store,
    configuration_resolver=investigation_configuration_resolver,
    resource_service=investigation_resource_service,
    run_projector=investigation_run_projector,
)
investigation_creation_tool_service = InvestigationCreationToolService(
    investigation_creation_service
)
investigation_creation_conversation_service = InvestigationCreationConversationService(
    tool_service=investigation_creation_tool_service,
    store=investigation_agent_service.store,
    report_service=investigation_agent_service,
    audit_result_store=audit_result_store,
    fake_runtime=settings.hermes_creation_fake_runtime,
    principal_resolver=(
        auth_store.principal_for_user if _authz_enabled() else None
    ),
)
# Turn subprocesses import this same composition rather than the launcher.
# Install the trusted runtime capability here so chat and API confirmation share it.
from .investigation_creation.geographic_runtime import install_runtime_geographic_capability
install_runtime_geographic_capability(
    investigation_creation_service, investigation_agent_service.store,
)
configure_hermes_investigation_creation_tools(
    investigation_creation_tool_service,
    principal_provider=investigation_creation_conversation_service.principal_for_session,
)
investigation_turn_executor = InvestigationTurnExecutor(
    investigation_agent_service,
    max_workers=settings.hermes_investigation_max_workers,
    process_runner=(None if settings.hermes_creation_fake_runtime else TurnProcessRunner(
        "report", timeout_seconds=settings.hermes_turn_timeout_seconds,
    )),
)
historical_report_workspace_store = HistoricalReportWorkspaceStore()
historical_report_demo_service = HistoricalReportDemoService(
    specs=HISTORICAL_REPORT_SPECS,
    workspace_store=historical_report_workspace_store,
    report_store=report_store,
    report_service=investigation_agent_service,
    executor=investigation_turn_executor,
    auto_register=settings.historical_report_demo_auto_register and not _authz_enabled(),
)
from .investigation.deletion import WorkspaceDeletionService, create_workspace_deletion_router

workspace_deletion_service = WorkspaceDeletionService(
    conversations=investigation_creation_conversation_service,
    creation_store=investigation_creation_store,
    reports=report_store,
    historical=historical_report_demo_service,
    report_service=investigation_agent_service,
)
app.include_router(create_workspace_deletion_router(workspace_deletion_service, principal_provider))
investigation_creation_turn_executor = InvestigationTurnExecutor(
    investigation_creation_conversation_service,
    max_workers=settings.hermes_investigation_max_workers,
    process_runner=(None if settings.hermes_creation_fake_runtime else TurnProcessRunner(
        "creation", timeout_seconds=settings.hermes_turn_timeout_seconds,
    )),
)
# Both creation and report agents use the same read-only product tools.
from backend.product_help.tools import ProductReadTools, configure as configure_product_reads
from backend.product_help.manual import load_manual
from backend.api.reporting import can_read_m3_report


def _product_read_principal(session_id):
    session = investigation_agent_service.store.get_session(session_id)
    if not session.owner_principal or session.status != "active":
        raise ValueError("当前会话不可用。")
    return auth_store.principal_for_user(session.owner_principal) if _authz_enabled() else Principal(session.owner_principal)


def _can_read_catalog_report(principal, item):
    try:
        historical_report_demo_service.require_report_access(item['id'], principal_id=principal.id)
    except Exception:
        return False
    return can_read_m3_report(investigation_creation_store, principal,
        report_version_id=item['id'], task_id=item['task_id'],
        historical_report_service=historical_report_demo_service,
        auth_service=auth_service if _authz_enabled() else None)


configure_product_reads(ProductReadTools(report_store=report_store,
    can_read=_can_read_catalog_report, principal_for_session=_product_read_principal))


# Phase 1 is opt-in: ordinary creation/report sessions keep their existing routes.
if settings.investigation_multi_round_enabled and not (
    settings.continuous_resource_session_enabled
    and os.environ.get('REPORT_COLLECTION_ENABLED') == '1'
    and os.environ.get('REPORT_COLLECTION_AGENT_DRIVEN') == '1'
):
    raise RuntimeError('多轮调查需要连续资源会话及自主报告查询同时启用。')
if os.environ.get("REPORT_COLLECTION_ENABLED") == "1":
    from backend.report_collection.service import ReportCollectionService
    from backend.report_collection.tools import configure as configure_collection
    from backend.report_collection.access import owns_report
    def _can_read_collection_report(principal, item):
        return owns_report(investigation_creation_store, principal, item, historical_report_demo_service)

    collection_service = ReportCollectionService(
        conversation=investigation_creation_conversation_service, report_store=report_store,
        can_read=_can_read_collection_report, path=settings.data_dir / "report-collections.sqlite3",
        agent_driven=os.environ.get("REPORT_COLLECTION_AGENT_DRIVEN") == "1",
        direct_delivery=os.environ.get("REPORT_COLLECTION_DIRECT_DELIVERY") == "1",
        direct_delivery_guidance=os.environ.get("REPORT_COLLECTION_DIRECT_DELIVERY_GUIDANCE") == "1",
        compact_history=os.environ.get("REPORT_COLLECTION_COMPACT_HISTORY") == "1")
    investigation_creation_conversation_service.report_collection = collection_service
    configure_collection(collection_service)


@app.get("/api/user-manual/images/{image_id}")
def user_manual_image(image_id: str):
    from fastapi.responses import Response
    image = load_manual()[2].get(image_id)
    if image is None:
        raise HTTPException(404, detail="手册图片不存在")
    return Response(image, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


app.include_router(
    create_reporting_router(
        report_store,
        r31_report_runtime,
        principal_provider=principal_provider,
        m3_run_store=investigation_creation_store,
        historical_report_service=historical_report_demo_service,
        outputs_dir=settings.outputs_dir,
        auth_service=auth_service if _authz_enabled() else None,
    )
)
app.include_router(
    create_investigation_creation_router(
        investigation_creation_service,
        principal_provider=principal_provider,
    )
)
app.include_router(create_ruleset_router(ruleset_service, principal_provider=principal_provider))
from .resource_management.api import create_resource_router
app.include_router(create_resource_router(investigation_creation_service, investigation_creation_conversation_service, principal_provider))
app.include_router(
    create_historical_report_router(
        historical_report_demo_service,
        principal_provider=principal_provider,
    )
)
app.include_router(
    create_investigation_router(
        investigation_agent_service,
        investigation_turn_executor,
        report_store=report_store,
        m3_run_store=investigation_creation_store,
        historical_report_service=historical_report_demo_service,
        principal_provider=principal_provider,
        auth_service=auth_service if _authz_enabled() else None,
    )
)
app.include_router(
    create_investigation_conversation_router(
        investigation_creation_conversation_service,
        investigation_creation_turn_executor,
        principal_provider=principal_provider,
        report_service=investigation_agent_service,
        report_executor=investigation_turn_executor,
        report_store=report_store,
        bind_report_session_owner=_authz_enabled(),
        visible_monitored_user=lambda account_id, principal: job_store.get_monitored_user(
            account_id, owner_user_id=None if not _authz_enabled() or principal.is_admin else principal.id
        ),
    )
)


app.include_router(create_attachment_router(investigation_creation_conversation_service, principal_provider))


def _looks_like_audio_url(url: str) -> bool:
    clean = str(url or "").split("?", 1)[0].split("#", 1)[0].lower()
    return any(clean.endswith(ext) for ext in AUDIO_URL_EXTENSIONS)


def _job_asset_path(item: dict, path_or_url: str | None) -> Path | None:
    value = str(path_or_url or "").strip()
    job_id = str(item.get("job_id") or "").strip()
    if not value or not job_id or value.startswith(("http://", "https://")):
        return None
    job_root = (settings.outputs_dir / job_id).resolve()
    marker = f"/outputs/{job_id}/"
    if marker in value:
        value = value.split(marker, 1)[1]
    target = Path(value).expanduser()
    if not target.is_absolute():
        target = job_root / value
    target = target.resolve()
    try:
        target.relative_to(job_root)
    except ValueError:
        return None
    return target


def _is_probably_video_file(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            header = handle.read(64)
    except OSError:
        return False
    if not header or header.startswith(AUDIO_FILE_SIGNATURES):
        return False
    if b"ftyp" in header[:16]:
        return True
    if header.startswith(b"\x1a\x45\xdf\xa3"):
        return True
    if header.startswith(b"RIFF") and b"AVI " in header[:16]:
        return True
    return False


def _is_valid_video_ref(item: dict, *refs: str | None) -> bool:
    saw_local_ref = False
    for ref in refs:
        value = str(ref or "").strip()
        if not value:
            continue
        if _looks_like_audio_url(value):
            return False
        asset_path = _job_asset_path(item, value)
        if asset_path:
            saw_local_ref = True
            if _is_probably_video_file(asset_path):
                return True
    return False if saw_local_ref else any(str(ref or "").startswith(("http://", "https://")) for ref in refs)


def _sanitize_audit_result_media(item: dict) -> dict:
    sanitized = dict(item)
    raw_index = sanitized.get("evidence_index")
    index = dict(raw_index) if isinstance(raw_index, dict) else {}
    if not index and not isinstance(sanitized.get("video_results"), list):
        return sanitized

    valid_video_units = []
    valid_video_sources: set[str] = set()
    for pos, unit in enumerate(index.get("video_units") or [], start=1):
        if not isinstance(unit, dict):
            continue
        if _is_valid_video_ref(
            sanitized,
            unit.get("asset_rel"),
            unit.get("local_path"),
            unit.get("path"),
            unit.get("url"),
            unit.get("video_url"),
            unit.get("video_play_url"),
            unit.get("video_download_url"),
        ):
            valid_video_units.append(unit)
            valid_video_sources.add(str(unit.get("source") or f"video:{pos}"))

    valid_video_results = []
    for result in sanitized.get("video_results") or []:
        if not isinstance(result, dict):
            continue
        if _is_valid_video_ref(
            sanitized,
            result.get("asset_rel"),
            result.get("local_path"),
            result.get("path"),
            result.get("url"),
            result.get("video_url"),
            result.get("video_play_url"),
            result.get("video_download_url"),
        ):
            valid_video_results.append(result)

    if isinstance(index, dict):
        index["video_units"] = valid_video_units
        if not valid_video_units and not valid_video_results:
            for key in (
                "timeline_frames",
                "review_sheets",
                "segment_reviews",
                "ocr_chunks",
                "asr_chunks",
                "moment_sheets",
                "moments",
                "precise_sheets",
                "asr_segments",
                "asr_raw",
                "ocr_items",
            ):
                index[key] = []
            index["evidence_catalog"] = [
                value
                for value in index.get("evidence_catalog") or []
                if not isinstance(value, dict)
                or not str(value.get("source") or "").startswith(("video:", "video_frame:", "video_audio:"))
            ]
        elif valid_video_sources:
            for key in (
                "timeline_frames",
                "review_sheets",
                "segment_reviews",
                "ocr_chunks",
                "asr_chunks",
                "moment_sheets",
                "moments",
                "precise_sheets",
                "asr_segments",
                "ocr_items",
                "evidence_catalog",
            ):
                values = index.get(key)
                if not isinstance(values, list):
                    continue
                index[key] = [
                    value
                    for value in values
                    if not isinstance(value, dict)
                    or not str(value.get("video_source") or value.get("source") or "").startswith(("video:", "video_frame:", "video_audio:"))
                    or any(
                        str(value.get("video_source") or value.get("source") or "").startswith(source)
                        for source in valid_video_sources
                    )
                ]
        valid_catalog_ids = {
            str(value.get("evidence_id") or "")
            for value in index.get("evidence_catalog") or []
            if isinstance(value, dict) and value.get("evidence_id")
        }
        if valid_catalog_ids and isinstance(index.get("final_evidence_refs"), list):
            index["final_evidence_refs"] = [
                value for value in index["final_evidence_refs"] if str(value) in valid_catalog_ids
            ]
        sanitized["evidence_index"] = index
    sanitized["video_results"] = valid_video_results
    return sanitized


class JobControlRequest(BaseModel):
    action: str
    analyze_limit: int = 0


def resume_job_and_requeue_run(job_id: str, operation, *args) -> None:
    """Finish a Job resume, then wake its interrupted Investigation Run."""
    try:
        operation(*args)
    finally:
        completed = job_store.get(job_id) or {}
    if str(completed.get("status") or "") != "completed":
        if str(completed.get("status") or "") == "failed":
            failure = failure_from_job(completed)
            error_message = str(completed.get("error") or "任务恢复失败")
            investigation_creation_store.fail_recovery_for_job(
                job_id,
                error_code=str(failure.get("code") or "crawl_resume_failed"),
                error_message=error_message,
            )
        return
    if investigation_creation_store.requeue_interrupted_run_for_job(job_id):
        job_store.log(
            job_id,
            "任务已从检查点完成，调查流程继续生成结果",
            stage="recovery",
        )


class ResumeJobTask:
    """Bound background callable that preserves the Job identity for diagnostics."""

    def __init__(self, job_id: str, operation) -> None:
        self.job_id = job_id
        self.operation = operation

    def run(self, *args) -> None:
        resume_job_and_requeue_run(self.job_id, self.operation, *args)


class AuditPolicyRequest(BaseModel):
    name: str = ""
    description: str = ""
    library_ids: list[str] = Field(default_factory=list)
    capabilities: list[str] = Field(default_factory=list)
    scoring_template: str = "balanced"
    rule_snapshot: dict = Field(default_factory=dict)
    ruleset_revision_id: str = ""
    config: dict = Field(default_factory=dict)


class AuditConfigRevisionRequest(BaseModel):
    policy_id: str


class MonitoredUserFromAuditResultRequest(BaseModel):
    audit_result_id: int
    topic_title: str | None = None


class CrawlerAccountCreateRequest(BaseModel):
    platform: str
    display_name: str
    platform_account_id: str = ""
    access_scope: Literal["private", "public"] = "private"
    proxy_id: str | None = None


class CrawlerAccountUpdateRequest(BaseModel):
    proxy_id: str | None = None
    expected_binding_revision: int | None = None
    display_name: str | None = None
    platform_account_id: str | None = None
    status: Literal["login_required", "disabled"] | None = None


class CommentUserRelationRequest(BaseModel):
    topic_title: str | None = None
    relation_context: dict = Field(default_factory=dict)


class CommentRiskUserProfile(BaseModel):
    id: str
    platform: str
    display_name: str
    public_douyin_id: str = ""
    sec_uid: str = ""
    profile_url: str = ""
    avatar_url: str = ""
    violation_count: int = 0
    high_risk_count: int = 0
    medium_risk_count: int = 0
    pending_review_count: int = 0
    comment_area_count: int = 0
    latest_at: str = ""
    comments: list[dict] = Field(default_factory=list)


class CommentRiskUserListResponse(BaseModel):
    items: list[CommentRiskUserProfile] = Field(default_factory=list)


class AuditResultReviewRequest(BaseModel):
    status: str = "reviewed"
    note: str = ""
    reviewer: str = ""


class LexiconKeywordRequest(BaseModel):
    category_id: str = ""
    keyword: str = ""
    match_type: str = "模糊"
    platform: str = "全平台"
    risk_level: str = "中"
    enabled: bool = True
    note: str = ""


class LexiconCategoryRequest(BaseModel):
    description: str | None = Field(default=None, max_length=2000)
    expected_version: int | None = None
    id: str = ""
    title: str = ""
    risk_label: str = ""
    terms: list[str] = Field(default_factory=list)
    platform_keywords: list[str] = Field(default_factory=list)
    platform_tags: list[str] = Field(default_factory=list)
    entries: list[dict] | None = None


class LexiconPromptProfileRequest(BaseModel):
    image_prompt: str = ""
    frame_prompt: str = ""
    fusion_prompt_template: str = ""


def prompt_profile_snapshot(category_id: str) -> dict:
    profile = lexicon_store.get_prompt_profile(category_id or "soft")
    return {
        key: value
        for key, value in profile.items()
        if key != "preview"
    }


def prepare_prompt_context(
    *,
    library_ids: list[str] | None,
    lexicon_category: str = "",
    capabilities: list[str] | None = None,
    scoring_template: str = "balanced",
    rule_snapshot: dict | None = None,
    force_composite: bool = False,
) -> dict:
    normalized_library_ids = normalize_library_ids(library_ids, lexicon_category or "soft")
    for resource_id in normalized_library_ids:
        _require_lexicon_access(resource_id, principal_provider())
    normalized_capabilities = normalize_capabilities(capabilities)
    if force_composite:
        libraries = lexicon_store.get_knowledge_packages(normalized_library_ids)
        compiled = compile_rule_profile(
            libraries=libraries,
            capabilities=normalized_capabilities,
            scoring_template=scoring_template,
            rule_snapshot=rule_snapshot or {},
        )
        normalized_rule_snapshot = compiled.get("rule_snapshot") or {}
        prompt_snapshot = {
            key: value
            for key, value in compiled.items()
            if key not in {"rule_snapshot"}
        }
        return {
            "library_ids": normalized_library_ids,
            "capabilities": normalized_capabilities,
            "scoring_template": scoring_template if scoring_template in TEMPLATE_IMPORTANCE else "balanced",
            "rule_snapshot": normalized_rule_snapshot,
            "prompt_profile_snapshot": prompt_snapshot,
        }
    primary_category = normalized_library_ids[0] if normalized_library_ids else (lexicon_category or "soft")
    return {
        "library_ids": normalized_library_ids,
        "capabilities": normalized_capabilities,
        "scoring_template": scoring_template if scoring_template in TEMPLATE_IMPORTANCE else "balanced",
        "rule_snapshot": rule_snapshot or {},
        "prompt_profile_snapshot": prompt_profile_snapshot(primary_category),
    }


def build_audit_config_revision_payload(
    *,
    source_policy_id: str = "",
    source_policy_name: str = "自定义审核配置",
    source_policy_version: str = "",
    library_ids: list[str] | None,
    lexicon_category: str = "soft",
    capabilities: list[str] | None,
    scoring_template: str = "balanced",
    rule_snapshot: dict | None = None,
    force_composite: bool = True,
) -> dict:
    context = prepare_prompt_context(
        library_ids=library_ids,
        lexicon_category=lexicon_category,
        capabilities=capabilities,
        scoring_template=scoring_template,
        rule_snapshot=rule_snapshot or {},
        force_composite=force_composite,
    )
    knowledge_packages = lexicon_store.get_knowledge_packages(context["library_ids"])
    rule = context.get("rule_snapshot") or {}
    prompt_snapshot = context.get("prompt_profile_snapshot") or {}
    audit_config = {
        "schema_version": "1.0",
        "source_policy_id": source_policy_id,
        "source_policy_name": source_policy_name,
        "source_policy_version": source_policy_version,
        "library_ids": context["library_ids"],
        "capabilities": context["capabilities"],
        "scoring_template": context["scoring_template"],
        "thresholds": rule.get("thresholds") or DEFAULT_THRESHOLDS,
        "scoring_rules": rule.get("scoring_rules") or [],
        "prompt_version": prompt_snapshot.get("prompt_version") or prompt_snapshot.get("version") or "",
    }
    hash_payload = {
        "audit_config": audit_config,
        "knowledge_package_snapshots": knowledge_packages,
        "rule_snapshot": rule,
        "prompt_profile_snapshot": prompt_snapshot,
    }
    config_hash = hashlib.sha256(
        json.dumps(hash_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]
    return {
        "source_policy_id": source_policy_id,
        "source_policy_name": source_policy_name,
        "source_policy_version": source_policy_version,
        "audit_config": audit_config,
        "knowledge_package_snapshots": knowledge_packages,
        "rule_snapshot": rule,
        "prompt_profile_snapshot": prompt_snapshot,
        "config_hash": config_hash,
        "context": context,
    }


def build_revision_payload_from_policy(policy: dict) -> dict:
    config = audit_policy_store.config_for_use(policy)
    ruleset_revision_id = str(config.get("ruleset_revision_id") or "").strip()
    if ruleset_revision_id:
        if not policy.get("published_config") or not policy.get("published_version"):
            raise HTTPException(
                status_code=409,
                detail="RuleSet-backed policy must be published before it can be frozen",
            )
        validate_audit_policy_ruleset_reference(config)
        thresholds = config.get("rule_snapshot", {}).get("thresholds")
        if not isinstance(thresholds, dict):
            thresholds = DEFAULT_THRESHOLDS
        policy_version = audit_policy_store.version_for_use(policy)
        compiled = ruleset_service.compile_for_execution(
            ruleset_revision_id,
            audit_policy={
                "policy_id": str(policy.get("id") or ""),
                "policy_name": str(policy.get("name") or "研判方案"),
                "policy_version": policy_version,
                "ruleset_revision_id": ruleset_revision_id,
                "policy_config": config,
                "library_ids": config.get("library_ids") or [],
                "capabilities": config.get("capabilities") or [],
                "scoring_template": str(config.get("scoring_template") or "balanced"),
                "thresholds": thresholds,
            },
            principal=principal_provider(),
        )
        prompt_snapshot = compiled["prompt_profile_snapshot"]
        rule_snapshot = compiled["rule_snapshot"]
        library_ids = normalize_library_ids(
            config.get("library_ids") or [],
            str(config.get("lexicon_category") or "gambling"),
        )
        capabilities = normalize_capabilities(config.get("capabilities") or [])
        scoring_template = (
            str(config.get("scoring_template") or "balanced")
            if str(config.get("scoring_template") or "balanced") in TEMPLATE_IMPORTANCE
            else "balanced"
        )
        audit_config = {
            "schema_version": 2,
            "source_policy_id": str(policy.get("id") or ""),
            "source_policy_name": str(policy.get("name") or "研判方案"),
            "source_policy_version": policy_version,
            "ruleset_ref": rule_snapshot["ruleset_ref"],
            "library_ids": library_ids,
            "capabilities": capabilities,
            "scoring_template": scoring_template,
            "thresholds": rule_snapshot["thresholds"],
            "prompt_version": prompt_snapshot["prompt_version"],
            "system_template_version": prompt_snapshot["system_template_version"],
            "compiler_version": prompt_snapshot["compiler_version"],
        }
        return {
            "source_policy_id": audit_config["source_policy_id"],
            "source_policy_name": audit_config["source_policy_name"],
            "source_policy_version": audit_config["source_policy_version"],
            "audit_config": audit_config,
            "knowledge_package_snapshots": [],
            "rule_snapshot": rule_snapshot,
            "prompt_profile_snapshot": prompt_snapshot,
            "config_hash": compiled["config_hash"],
            "context": {
                "library_ids": library_ids,
                "capabilities": capabilities,
                "scoring_template": scoring_template,
                "rule_snapshot": rule_snapshot,
                "prompt_profile_snapshot": prompt_snapshot,
            },
        }
    return build_audit_config_revision_payload(
        source_policy_id=str(policy.get("id") or ""),
        source_policy_name=str(policy.get("name") or "研判方案"),
        source_policy_version=audit_policy_store.version_for_use(policy),
        library_ids=config.get("library_ids") or [],
        lexicon_category=str(config.get("lexicon_category") or "soft"),
        capabilities=config.get("capabilities") or [],
        scoring_template=str(config.get("scoring_template") or "balanced"),
        rule_snapshot=config.get("rule_snapshot") or {},
        force_composite=True,
    )


def activate_audit_config_revision(job_id: str, revision: dict) -> None:
    audit_config = revision.get("audit_config") or {}
    job_store.update(
        job_id,
        current_audit_config_revision_id=revision.get("id"),
        lexicon_category=(audit_config.get("library_ids") or ["soft"])[0],
        library_ids=audit_config.get("library_ids") or [],
        capabilities=audit_config.get("capabilities") or [],
        scoring_template=audit_config.get("scoring_template") or "balanced",
        rule_snapshot=revision.get("rule_snapshot") or {},
        prompt_profile_snapshot=revision.get("prompt_profile_snapshot") or {},
    )


def create_revision_from_payload(job_id: str, payload: dict, *, created_by: str = "") -> dict:
    revision = audit_config_revision_store.create(
        job_id=job_id,
        created_by=created_by or "system",
        source_policy_id=payload.get("source_policy_id") or "",
        source_policy_name=payload.get("source_policy_name") or "",
        source_policy_version=payload.get("source_policy_version") or "",
        audit_config=payload.get("audit_config") or {},
        knowledge_package_snapshots=payload.get("knowledge_package_snapshots") or [],
        rule_snapshot=payload.get("rule_snapshot") or {},
        prompt_profile_snapshot=payload.get("prompt_profile_snapshot") or {},
        config_hash=payload.get("config_hash") or "",
    )
    activate_audit_config_revision(job_id, revision)
    return revision


def validate_audit_policy_ruleset_reference(config: dict) -> None:
    revision_id = str((config or {}).get("ruleset_revision_id") or "").strip()
    if not revision_id:
        return
    try:
        compiled = ruleset_service.compile_for_execution(
            revision_id,
            audit_policy={
                "ruleset_revision_id": revision_id,
                "policy_config": config,
                "library_ids": config.get("library_ids") or [],
                "capabilities": config.get("capabilities") or [],
                "scoring_template": str(config.get("scoring_template") or "balanced"),
                "thresholds": (config.get("rule_snapshot") or {}).get("thresholds")
                if isinstance(config.get("rule_snapshot"), dict)
                else DEFAULT_THRESHOLDS,
            },
            principal=principal_provider(),
        )
    except (RuleSetRevisionNotFoundError, RuleSetNotFoundError) as exc:
        raise HTTPException(status_code=404, detail="Published RuleSetRevision not found") from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if str(compiled["audit_policy_snapshot"].get("ruleset_revision_id") or "") != revision_id:
        raise HTTPException(status_code=400, detail="RuleSet Foundation pilot only supports gambling")


def enabled_keywords_for_categories(category_ids: list[str]) -> list[str]:
    seen = set()
    keywords = []
    for category_id in category_ids:
        for keyword in lexicon_store.enabled_search_keywords(category_id):
            cleaned = keyword.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                keywords.append(cleaned)
    return keywords


def parse_form_list(value: str) -> list[str]:
    text = (value or "").strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            loaded = json.loads(text)
            if isinstance(loaded, list):
                return [str(item).strip() for item in loaded if str(item).strip()]
        except json.JSONDecodeError:
            pass
    return [item.strip() for item in text.split(",") if item.strip()]


def parse_form_dict(value: str) -> dict:
    text = (value or "").strip()
    if not text:
        return {}
    try:
        loaded = json.loads(text)
    except json.JSONDecodeError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def validate_creator_url(platform: str, creator_url: str, *, allow_legacy_id: bool = False) -> str:
    try:
        return validate_creator_url_contract(
            platform,
            creator_url,
            allow_legacy_id=allow_legacy_id,
        )
    except CreatorUrlValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def resolve_creator_url(platform: str, creator_url: str, *, allow_legacy_id: bool = False) -> str:
    try:
        return resolve_creator_url_contract(platform, creator_url, allow_legacy_id=allow_legacy_id)
    except CreatorUrlValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def normalize_relation_context(value: dict | None) -> dict:
    context = dict(value or {})
    if not context:
        return {}
    source = str(context.get("source") or "").strip()
    if source != "comment_user_analysis":
        raise HTTPException(status_code=400, detail=f"Unsupported relation_context source: {source or 'unknown'}")
    try:
        parent_id = int(context.get("parent_audit_result_id") or 0)
    except (TypeError, ValueError):
        parent_id = 0
    if parent_id <= 0:
        raise HTTPException(status_code=400, detail="relation_context.parent_audit_result_id is required")
    context["parent_audit_result_id"] = parent_id
    return context


def relation_context_parent_result(context: dict) -> dict | None:
    if not context:
        return None
    result = audit_result_store.get_result(int(context.get("parent_audit_result_id") or 0))
    if not result:
        raise HTTPException(status_code=404, detail="Parent audit result not found")
    return result


def profile_url_identity(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parsed = urlparse(text)
    except ValueError:
        return text.rstrip("/").lower()
    if not parsed.scheme or not parsed.netloc:
        return text.rstrip("/").lower()
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}{parsed.path.rstrip('/')}"


def ensure_relation_context_matches_creator(context: dict, creator_url: str) -> dict:
    if not context:
        return {}
    next_context = dict(context)
    context_url = str(next_context.get("suspect_profile_url") or "").strip()
    if context_url and profile_url_identity(context_url) != profile_url_identity(creator_url):
        raise HTTPException(status_code=400, detail="relation_context.suspect_profile_url must match creator_url")
    next_context["suspect_profile_url"] = creator_url
    return next_context


def enrich_job(job: dict, *, risk_summary: dict | None = None) -> dict:
    from .investigation_creation.adapters import _public_job_logs

    enriched = dict(job)
    enriched["logs"] = _public_job_logs(enriched.get("logs") or [])
    control = enriched.get("control") or {}
    stats = ingestion_store.stats_for_task(enriched["id"])
    status = str(enriched.get("status") or "")
    enriched["display_name"] = JobStore.display_title(enriched)

    persisted_crawl_status = str(enriched.get("crawl_status") or "")
    persisted_analysis_status = str(enriched.get("analysis_status") or "")
    if not enriched.get("run_crawler"):
        crawl_status = "skipped"
    elif control.get("stop_all_requested"):
        crawl_status = "stopping"
    elif persisted_crawl_status and persisted_crawl_status != "pending":
        crawl_status = persisted_crawl_status
    elif status in {"crawl_paused", "stopped", "interrupted"} or control.get("crawl_stop_requested"):
        crawl_status = "stopped"
    elif status in {"completed", "analysis_paused", "analysis_stopped"}:
        crawl_status = "completed"
    elif status == "failed":
        crawl_status = "failed"
    elif status in {"running", "crawl_pausing", "queued", "analysis_stopping"}:
        crawl_status = "running"
    else:
        crawl_status = "unknown"

    if control.get("stop_all_requested") or status == "stopped":
        analysis_status = "stopping" if control.get("stop_all_requested") else "stopped"
    elif persisted_analysis_status and persisted_analysis_status != "pending":
        analysis_status = persisted_analysis_status
    elif status == "interrupted":
        analysis_status = "pending"
    elif status == "analysis_stopped":
        analysis_status = "stopped"
    elif control.get("analysis_stop_requested") or status == "analysis_stopping":
        analysis_status = "stopping"
    elif control.get("analysis_paused") or status == "analysis_paused":
        analysis_status = "paused"
    elif status in {"running", "analysis_running", "crawl_pausing"}:
        analysis_status = "running"
    elif status == "completed" and stats.get("failed_analysis_count", 0) > 0:
        analysis_status = "partial"
    elif stats["pending_analysis_count"] > 0:
        analysis_status = "pending"
    elif stats["completed_analysis_count"] > 0 or status == "completed":
        analysis_status = "completed"
    else:
        analysis_status = "idle"

    enriched["task_stats"] = stats
    enriched["risk_summary"] = (
        risk_summary if risk_summary is not None
        else audit_result_store.risk_summaries_for_jobs((enriched["id"],))[enriched["id"]]
    )
    if enriched.get("crawl_mode") == "creator" and not enriched.get("creator_nickname"):
        author = audit_result_store.representative_author_for_job(enriched["id"])
        nickname = str(author.get("nickname") or "").strip()
        if nickname:
            enriched["creator_nickname"] = nickname
            enriched["creator_author"] = author
    enriched["crawl_status"] = crawl_status
    enriched["analysis_status"] = analysis_status
    actions = available_job_actions(enriched, stats)
    from backend.task_admission.presentation import admission_actions, creator_delivery_resume
    admission = investigation_creation_store.admission.for_task(job["id"]) if _authz_enabled() else None
    preferred_account_id = str(
        ((control.get("execution_account") or {}).get("id"))
        or enriched.get("crawler_account_id")
        or ""
    ).strip()
    if (
        actions.get("resume_crawl")
        and (_authz_enabled() or preferred_account_id)
        and not creator_delivery_resume(enriched, admission)
        and not _available_crawler_accounts_for_job(enriched)
    ):
        # Keep the UI control in sync with the endpoint guard. A fresh GET will
        # reopen it when cooldown expires or a login refresh clears cooldown.
        actions["resume_crawl"] = False
    from backend.audit_agent.geographic_status import geographic_resume_blocker
    if actions.get("resume_crawl"):
        blocker = geographic_resume_blocker(enriched, job_store.db_path)
        if blocker:
            actions["resume_crawl"] = False
            enriched["recovery_blocker"] = blocker
    enriched["available_actions"] = admission_actions(actions, admission)
    if admission and admission["state"] == "RELEASED" and admission["end_requested_at"]:
        enriched.update(crawl_status="stopped", analysis_status="stopped")
    revision_id = str(enriched.get("current_audit_config_revision_id") or "")
    if revision_id:
        revision = audit_config_revision_store.get(revision_id)
        if revision:
            enriched["current_audit_config_revision"] = {
                "id": revision.get("id"),
                "version": revision.get("version"),
                "source_policy_id": revision.get("source_policy_id"),
                "source_policy_name": revision.get("source_policy_name"),
                "source_policy_version": revision.get("source_policy_version"),
                "config_hash": revision.get("config_hash"),
                "effective_from": revision.get("effective_from"),
                "prompt_version": (revision.get("prompt_profile_snapshot") or {}).get("prompt_version", ""),
                "audit_config": revision.get("audit_config") or {},
            }
    return redact_authoritative_m3_crawler_account(
        redact_public_pool_crawler_account(enriched)
    )


def _redact_crawler_account_details(job: dict, *, log_markers: tuple[str, ...]) -> dict:
    public_job = dict(job)
    public_job.pop("crawler_account_id", None)
    public_job.pop("crawler_account_display_name", None)
    for field in ("requested_config", "effective_config"):
        if isinstance(public_job.get(field), dict):
            config = dict(public_job[field])
            config.pop("crawler_account_id", None)
            public_job[field] = config
    if isinstance(public_job.get("control"), dict):
        control = dict(public_job["control"])
        control.pop("execution_account", None)
        public_job["control"] = control
    public_job["logs"] = [
        dict(item)
        for item in public_job.get("logs") or []
        if not any(
            marker in str(item.get("message") or "") for marker in log_markers
        )
    ]
    return public_job


def _job_crawler_account_id(job: dict) -> str:
    for value in (
        job.get("crawler_account_id"),
        ((job.get("control") or {}).get("execution_account") or {}).get("id"),
        (job.get("effective_config") or {}).get("crawler_account_id"),
        (job.get("requested_config") or {}).get("crawler_account_id"),
    ):
        normalized = str(value or "").strip()
        if normalized:
            return normalized
    return ""


def redact_public_pool_crawler_account(job: dict) -> dict:
    account_id = _job_crawler_account_id(job)
    if not account_id:
        return job
    account = crawler_account_store.get(account_id)
    if account is not None:
        shared = str(account.get("access_scope") or "private") == "public"
    else:
        owner_user_id = str(job.get("owner_user_id") or "").strip()
        shared = bool(
            _authz_enabled()
            and owner_user_id
            and not auth_store.owns_crawler_account(owner_user_id, account_id)
        )
    if not shared:
        return job
    return _redact_crawler_account_details(job, log_markers=("执行账号：",))


def redact_authoritative_m3_crawler_account(job: dict) -> dict:
    if not str(job.get("id") or "").startswith("m3-"):
        return job
    return _redact_crawler_account_details(
        job,
        log_markers=("执行账号", "采集账号"),
    )


def validate_crawler_account_for_job(
    account_id: str | None,
    platform: str,
    *,
    principal: Principal | None = None,
) -> dict | None:
    normalized_id = str(account_id or "").strip()
    if not normalized_id:
        return None
    account = crawler_account_store.get(normalized_id)
    if not account:
        raise HTTPException(status_code=404, detail="采集账号不存在")
    if (
        principal is not None
        and _authz_enabled()
        and not _can_use_crawler_account(principal, account)
    ):
        raise HTTPException(status_code=404, detail="采集账号不存在")
    if account["platform"] != platform:
        raise HTTPException(status_code=400, detail="采集账号与任务平台不匹配")
    if account["status"] != "active":
        raise HTTPException(status_code=409, detail="采集账号当前不可用，请重新登录或启用账号")
    if not account["has_auth_state"]:
        raise HTTPException(status_code=409, detail="采集账号尚未登录")
    if account_is_cooling_down(account):
        reason = "平台验证" if account.get("failure_kind") == "verify" else "平台限流"
        raise HTTPException(
            status_code=409,
            detail=f"采集账号因{reason}正在冷却，请在冷却结束后重试或选择其他账号",
        )
    return account


@app.on_event("startup")
def recover_interrupted_jobs():
    crawler_login_v2_manager.recover_interrupted()
    crawler_login_v2_manager.operations.prune(retention_days=settings.crawler_login_v2_operation_retention_days)
    deleted_results = audit_result_store.delete_for_archived_jobs()
    if deleted_results:
        print(f"[startup] deleted results for archived jobs: {deleted_results}")
    # The durable worker reconciles admissions under the execution fence.
    # An API restart must not rewrite another process's live Job state.
    is_worker_managed = investigation_creation_store.manages_job
    recovered = job_store.recover_interrupted_jobs(is_worker_managed=is_worker_managed)
    requeued_analysis = ingestion_store.reset_all_analyzing(is_worker_managed=is_worker_managed)
    if recovered:
        print(f"[startup] recovered interrupted jobs: {recovered}")
    if requeued_analysis:
        print(f"[startup] requeued orphaned analysis items: {requeued_analysis}")
    investigation_recovery = investigation_turn_executor.recover()
    if any(investigation_recovery.values()):
        print(f"[startup] investigation Turn recovery: {investigation_recovery}")
    creation_recovery = investigation_creation_turn_executor.recover()
    if any(creation_recovery.values()):
        print(f"[startup] creation Turn recovery: {creation_recovery}")


@app.on_event("shutdown")
def stop_crawler_account_login_sessions():
    crawler_account_login_manager.shutdown()
    crawler_login_v2_manager.shutdown()
    investigation_turn_executor.shutdown(wait=True)
    investigation_creation_turn_executor.shutdown(wait=True)
    investigation_agent_service.close()
    investigation_creation_conversation_service.close()


@app.get("/")
def index():
    return FileResponse(FRONTEND_DIR / "index.html")


@app.get("/saas")
def saas_index():
    return FileResponse(ROOT / "saas-demo.html")


@app.get("/saas-v2")
@app.get("/saas-v2/")
@app.get("/saas-v2/{path:path}")
def saas_v2_index(path: str = ""):
    index_path = FRONTEND_V2_DIST_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="frontend-v2 has not been built")
    return FileResponse(index_path)


@app.get("/styles.css")
def styles():
    return FileResponse(FRONTEND_DIR / "styles.css", media_type="text/css")


@app.get("/app.js")
def app_js():
    return FileResponse(FRONTEND_DIR / "app.js", media_type="text/javascript")


@app.get("/config.js")
def config_js():
    return FileResponse(FRONTEND_DIR / "config.js", media_type="text/javascript")


@app.get("/api/config")
def get_config(principal: Principal = Depends(principal_provider)):
    runtime_boundary_error = runtime_data_directory_error(
        data_dir=settings.data_dir,
        account_db_path=crawler_account_store.db_path,
        outputs_dir=settings.outputs_dir,
    )
    return {
        "supported_platforms": sorted(SUPPORTED_PLATFORMS),
        "default_keyword": "泳装",
        "has_api_key": bool(settings.dashscope_api_key),
        "model_base_url": settings.dashscope_base_url,
        "qwen_text_model": settings.qwen_text_model,
        "qwen_vl_model": settings.qwen_vl_model,
        "qwen_image_audit_model": settings.qwen_image_audit_model,
        "qwen_contact_sheet_model": settings.qwen_contact_sheet_model,
        "asr_translate_model": settings.asr_translate_model,
        "qwen_use_response_format": settings.qwen_use_response_format,
        "vl_image_max_side": settings.vl_image_max_side,
        "vl_image_quality": settings.vl_image_quality,
        "asr_engine": settings.asr_engine,
        "asr_language": settings.asr_language,
        "asr_device": settings.asr_device,
        "whisper_model": settings.whisper_model,
        "whisper_device": settings.whisper_device,
        "whisper_compute_type": settings.whisper_compute_type,
        "whisper_cpu_fallback": settings.whisper_cpu_fallback,
        "dolphin_model": settings.dolphin_model,
        "dolphin_lang_sym": settings.dolphin_lang_sym,
        "dolphin_region_sym": settings.dolphin_region_sym,
        "dolphin_word_timestamp": settings.dolphin_word_timestamp,
        "dolphin_predict_time": settings.dolphin_predict_time,
        "use_remote_mms_asr": settings.use_remote_mms_asr,
        "remote_mms_asr_base_url": settings.remote_mms_asr_base_url,
        "mms_model": settings.mms_model,
        "mms_target_lang": settings.mms_target_lang,
        "asr_translate_engine": settings.asr_translate_engine,
        "hymt_model": settings.hymt_model,
        "use_remote_asr": settings.use_remote_asr,
        "use_remote_vlm": settings.use_remote_vlm,
        "use_remote_llm": settings.use_remote_llm,
        "use_remote_translation": settings.use_remote_translation,
        "use_remote_ocr": settings.use_remote_ocr,
        "ocr_enabled": settings.ocr_enabled,
        "ocr_engine": settings.ocr_engine,
        "ocr_concurrency": settings.ocr_concurrency,
        "ocr_language_hint": settings.ocr_language_hint,
        "ocr_sample_fps": settings.ocr_sample_fps,
        "ocr_paddle_prompt_preset": settings.ocr_paddle_prompt_preset,
        "ocr_paddle_prompt_compose": settings.ocr_paddle_prompt_compose,
        "max_video_frames": settings.max_video_frames,
        "video_review_max_frames": settings.video_review_max_frames,
        "video_ocr_max_frames": settings.video_ocr_max_frames,
        "video_moment_concurrency": settings.video_moment_concurrency,
        "video_scene_threshold": settings.video_scene_threshold,
        "video_fps_floor_seconds": settings.video_fps_floor_seconds,
        "remote_inference_base_url": settings.remote_inference_base_url,
        "remote_asr_base_url": settings.remote_asr_base_url,
        "remote_translation_base_url": settings.remote_translation_base_url,
        "remote_ocr_base_url": settings.remote_ocr_base_url,
        "media_crawler_dir": (
            str(settings.media_crawler_dir)
            if not _authz_enabled() or principal.is_admin
            else ""
        ),
        "crawler_max_concurrency": settings.crawler_max_concurrency,
        "crawler_sleep_seconds": settings.crawler_sleep_seconds,
        "outputs_dir": (
            str(settings.outputs_dir)
            if not _authz_enabled() or principal.is_admin
            else ""
        ),
        "runtime_data_dir": (
            str(settings.data_dir)
            if not _authz_enabled() or principal.is_admin
            else ""
        ),
        "runtime_backend_port": os.getenv("XHS_AUDIT_BACKEND_PORT", ""),
        "runtime_boundary_error": (
            runtime_boundary_error
            if not _authz_enabled() or principal.is_admin
            else ""
        ),
        "activity_stream_enabled": settings.activity_stream_enabled,
        "answer_stream_enabled": settings.answer_stream_enabled,
        "creation_answer_stream_enabled": settings.creation_answer_stream_enabled,
        "activity_recovery_turn_limit": settings.activity_recovery_turn_limit,
        "stream_replay_batch_size": settings.stream_replay_batch_size,
        "risk_rule_defaults": {
            "capabilities": DEFAULT_CAPABILITIES,
            "thresholds": DEFAULT_THRESHOLDS,
            "importance_scores": IMPORTANCE_SCORES,
            "templates": TEMPLATE_IMPORTANCE,
        },
    }


@app.get("/api/outputs")
def list_outputs(principal: Principal = Depends(principal_provider)):
    _require_admin(principal)
    return {"outputs": MediaCrawlerAdapter().list_existing_outputs()}


# FastAPI's default validation body includes rejected input values. Proxy inputs
# may contain credentials, so preserve validation locations without echoing input.
@app.exception_handler(RequestValidationError)
async def proxy_request_validation_handler(request: Request, exc: RequestValidationError):
    if request.url.path.startswith("/api/crawler-proxies"):
        return JSONResponse(status_code=422, content={"detail": [
            {"loc": error["loc"], "type": error["type"], "msg": "Invalid proxy field"}
            for error in exc.errors()
        ]})
    return await request_validation_exception_handler(request, exc)


class CrawlerProxyEndpointRequest(BaseModel):
    scheme: Literal["http"] = "http"
    host: str
    port: int = Field(ge=1, le=65535)


class CrawlerProxyCredentialsRequest(BaseModel):
    username: str = ""
    password: str = ""


class CrawlerProxyCreateRequest(BaseModel):
    display_name: str
    endpoint: CrawlerProxyEndpointRequest
    credentials: CrawlerProxyCredentialsRequest | None = None
    provider: Literal["wukong", "manual"] = "wukong"
    expires_at: float | None = None
    max_bound_accounts: int = Field(default=1, ge=1)
    max_active_accounts: int = Field(default=1, ge=1)


class CrawlerProxyUpdateRequest(BaseModel):
    expected_revision: int = Field(ge=1)
    display_name: str | None = None
    endpoint: CrawlerProxyEndpointRequest | None = None
    credentials: CrawlerProxyCredentialsRequest | None = None
    clear_credentials: bool = False
    expires_at: float | None = None
    max_bound_accounts: int | None = Field(default=None, ge=1)
    max_active_accounts: int | None = Field(default=None, ge=1)
    status: Literal["active", "maintenance", "unavailable", "expired", "exit_changed"] | None = None


def _crawler_proxy_store():
    from .audit_agent.crawler_route import get_proxy_store
    return get_proxy_store(account_store=crawler_account_store)


def _can_use_crawler_proxy(principal, proxy_id):
    return (not _authz_enabled() or principal.is_admin or
            auth_store.has_grant(principal.id, "crawler-proxy", str(proxy_id), "use"))


def _require_crawler_proxy(proxy_id, principal):
    resource = _crawler_proxy_store().get(proxy_id)
    if not resource or not _can_use_crawler_proxy(principal, proxy_id):
        raise HTTPException(404, detail="Crawler proxy not found")
    return resource


def _proxy_http_error(exc):
    code = str(exc).split(":", 1)[0]
    status = 409 if code in {"PROXY_BUSY", "PROXY_CAPACITY_EXCEEDED", "PROXY_REVISION_MISMATCH", "PROXY_BINDING_CAPACITY", "PROXY_IN_USE", "PROXY_CAPACITY_CONFLICT", "PROXY_RESOURCE_BOUND"} else 400
    return HTTPException(status, detail=code if code.startswith("PROXY_") else "Invalid proxy configuration")


def _crawler_proxy_readonly_view(resource: dict) -> dict:
    return {key: value for key, value in resource.items()
            if key not in {"endpoint", "observed_exit_ip", "shared_exit_key"}}


@app.get("/api/crawler-proxies")
def list_crawler_proxies(principal: Principal = Depends(principal_provider)):
    items = [item for item in _crawler_proxy_store().list() if _can_use_crawler_proxy(principal, item["id"])]
    if _authz_enabled() and not principal.is_admin:
        items = [_crawler_proxy_readonly_view(item) for item in items]
    return {"items": items, "enabled": settings.crawler_proxy_enabled,
            "max_active_accounts_cap": _crawler_proxy_store().max_active_limit,
            "can_manage": not _authz_enabled() or principal.is_admin}


@app.get("/api/crawler-proxies/{proxy_id}")
def get_crawler_proxy(proxy_id: str, principal: Principal = Depends(principal_provider)):
    resource = _require_crawler_proxy(proxy_id, principal)
    return {"item": resource if not _authz_enabled() or principal.is_admin else _crawler_proxy_readonly_view(resource)}


@app.post("/api/crawler-proxies", status_code=201)
def create_crawler_proxy(request: CrawlerProxyCreateRequest, principal: Principal = Depends(principal_provider)):
    _require_admin(principal)
    try:
        return {"item": _crawler_proxy_store().create(**request.model_dump())}
    except (ValueError, CollectionRouteError) as exc:
        raise _proxy_http_error(exc) from exc


@app.patch("/api/crawler-proxies/{proxy_id}")
def update_crawler_proxy(proxy_id: str, request: CrawlerProxyUpdateRequest, principal: Principal = Depends(principal_provider)):
    _require_admin(principal)
    _require_crawler_proxy(proxy_id, principal)
    try:
        fields = request.model_dump(exclude_unset=True)
        if fields.get("status") == "active":
            from .audit_agent.crawler_route import activate_proxy_route
            return {"item": activate_proxy_route(proxy_id, account_store=crawler_account_store, **fields)}
        return {"item": _crawler_proxy_store().update(proxy_id, **fields)}
    except (ValueError, CollectionRouteError) as exc:
        raise _proxy_http_error(exc) from exc


class CrawlerProxyRecoverRequest(BaseModel):
    expected_revision: int = Field(ge=1)


@app.post("/api/crawler-proxies/{proxy_id}/recover")
def recover_crawler_proxy(proxy_id: str, request: CrawlerProxyRecoverRequest,
                          principal: Principal = Depends(principal_provider)):
    _require_admin(principal)
    _require_crawler_proxy(proxy_id, principal)
    try:
        from .audit_agent.crawler_route import activate_proxy_route
        return {"item": activate_proxy_route(proxy_id, expected_revision=request.expected_revision, account_store=crawler_account_store)}
    except (ValueError, CollectionRouteError) as exc:
        raise _proxy_http_error(exc) from exc


class CrawlerProxyProbeRequest(BaseModel):
    account_id: str
    expected_revision: int = Field(ge=1)


@app.post("/api/crawler-proxies/{proxy_id}/probe")
def probe_crawler_proxy(proxy_id: str, request: CrawlerProxyProbeRequest,
                        principal: Principal = Depends(principal_provider)):
    _require_admin(principal)
    resource = _require_crawler_proxy(proxy_id, principal)
    account = _require_crawler_account(request.account_id, principal, permission="use")
    if account.get("platform") != "dy" or account.get("proxy_id") != proxy_id:
        raise HTTPException(400, detail="PROXY_CONFIG_INVALID")
    if resource["config_revision"] != request.expected_revision:
        raise HTTPException(409, detail="PROXY_REVISION_MISMATCH")
    try:
        from .audit_agent.crawler_route import probe_account_route
        result = probe_account_route(request.account_id, principal.id,
            expected_binding_revision=account["binding_revision"],
            expected_config_revision=request.expected_revision, proxy_id=proxy_id,
            account_store=crawler_account_store, auth_store=auth_store)
        # Diagnostic results never expose route snapshots or proxy credentials.
        safe = {key: result[key] for key in (
            "schema_version", "proxy_id", "account_id", "config_revision", "binding_revision",
            "observed_exit_ip", "observed_at", "status"
        ) if key in result}
        safe["business_enabled"] = False
        return {"item": safe}
    except (ValueError, CollectionRouteError) as exc:
        raise _proxy_http_error(exc) from exc


@app.delete("/api/crawler-proxies/{proxy_id}", status_code=204)
def delete_crawler_proxy(proxy_id: str, expected_revision: int, principal: Principal = Depends(principal_provider)):
    _require_admin(principal)
    _require_crawler_proxy(proxy_id, principal)
    try:
        _crawler_proxy_store().delete(proxy_id, expected_revision=expected_revision)
    except (ValueError, CollectionRouteError) as exc:
        raise _proxy_http_error(exc) from exc


@app.get("/api/crawler-accounts")
def list_crawler_accounts(principal: Principal = Depends(principal_provider)):
    accounts = _authorized_crawler_accounts(principal)
    visible = (
        accounts
        if not _authz_enabled() or principal.is_admin
        else [item for item in accounts if item.get("access_scope") != "public"]
    )
    return {"items": visible, "shared_pool": _shared_crawler_pool_summary()}


def _shared_crawler_pool_summary() -> dict:
    from backend.task_admission.resources import acquire_account_handle

    shared = [
        item
        for item in crawler_account_store.list()
        if str(item.get("access_scope") or "private") == "public"
    ]
    ready = busy = 0
    available_ids = {item["id"] for platform in {item["platform"] for item in shared}
                     for item in crawler_account_store.available_accounts(platform)}
    by_platform: dict[str, dict[str, int]] = {}
    for account in shared:
        platform = str(account.get("platform") or "")
        platform_summary = by_platform.setdefault(
            platform, {"total": 0, "ready": 0, "busy": 0, "unavailable": 0}
        )
        platform_summary["total"] += 1
        usable = (
            account.get("status") == "active"
            and account.get("has_auth_state")
            and not account_is_cooling_down(account)
            and account["id"] in available_ids
            and not _crawler_account_collection_block_reason(account, Principal("shared-pool", role="admin"))
        )
        if not usable:
            platform_summary["unavailable"] += 1
            continue
        handle = acquire_account_handle(platform, str(account["id"]), account_store=crawler_account_store)
        if handle is None:
            busy += 1
            platform_summary["busy"] += 1
            continue
        handle.close()
        ready += 1
        platform_summary["ready"] += 1
    return {
        "total": len(shared),
        "ready": ready,
        "busy": busy,
        "unavailable": len(shared) - ready - busy,
        "by_platform": by_platform,
    }


@app.post("/api/crawler-accounts", status_code=201)
def create_crawler_account(
    request: CrawlerAccountCreateRequest,
    principal: Principal = Depends(principal_provider),
):
    request.platform = str(request.platform or "").strip().lower()
    if request.access_scope == "public":
        _require_admin(principal)
    selected_default_proxy = (settings.crawler_proxy_enabled and request.platform == "dy"
                              and "proxy_id" not in request.model_fields_set)
    if selected_default_proxy:
        pool_ids = _default_crawler_proxy_pool(principal)
        if not pool_ids:
            raise HTTPException(400, detail="PROXY_CONFIGURATION_REQUIRED")
        try:
            resource = _crawler_proxy_store().select_pool_resource(pool_ids)
        except ValueError as exc:
            raise _proxy_http_error(exc) from exc
        if resource is None:
            raise HTTPException(409, detail="PROXY_UNAVAILABLE")
        request.proxy_id = resource["id"]
    if request.proxy_id:
        if request.platform != "dy":
            raise HTTPException(400, detail="Proxy routing currently supports dy only")
        resource = _require_crawler_proxy(request.proxy_id, principal)
        import time
        if resource["status"] != "active" or selected_default_proxy and (resource["stop_reason"]
                or resource["expires_at"] is None or resource["expires_at"] <= time.time()
                or resource["cooldown_until"] is not None and resource["cooldown_until"] > time.time()):
            raise HTTPException(409, detail="PROXY_UNAVAILABLE")
    elif settings.crawler_proxy_enabled and request.platform == "dy":
        raise HTTPException(400, detail="PROXY_BINDING_REQUIRED")
    item = None
    try:
        item = crawler_account_store.create(
            platform=request.platform,
            display_name=request.display_name,
            platform_account_id=request.platform_account_id,
            access_scope=request.access_scope,
        )
        if request.proxy_id:
            excluded = set()
            while True:
                try:
                    item = _crawler_proxy_store().bind(str(item["id"]), request.proxy_id, expected_binding_revision=int(item.get("binding_revision") or 0),
                        **({"route_mode": "proxy_preferred"} if selected_default_proxy and settings.crawler_safety_enabled else {}))
                    break
                except (ValueError, CollectionRouteError) as exc:
                    if not selected_default_proxy or str(exc) not in {"PROXY_CAPACITY_CONFLICT", "PROXY_BUSY"}:
                        raise
                    excluded.add(request.proxy_id)
                    resource = _crawler_proxy_store().select_pool_resource(pool_ids, exclude_ids=excluded)
                    if resource is None:
                        raise ValueError("PROXY_CAPACITY_CONFLICT") from exc
                    request.proxy_id = resource["id"]
        if _authz_enabled() and request.access_scope == "private":
            try:
                auth_store.register_crawler_account(str(item["id"]), principal.id)
            except Exception:
                # No profile/login exists yet. Never publish an ownerless new account.
                crawler_account_store.delete(str(item["id"]))
                raise
    except (ValueError, CollectionRouteError) as exc:
        if item is not None:
            crawler_account_store.delete(str(item["id"]))
        raise _proxy_http_error(exc) from exc
    return {"item": _crawler_account_public_view(item, principal)}


@app.patch("/api/crawler-accounts/{account_id}")
def update_crawler_account(
    account_id: str,
    request: CrawlerAccountUpdateRequest,
    principal: Principal = Depends(principal_provider),
):
    if {"proxy_id", "expected_binding_revision"} & request.model_fields_set:
        raise HTTPException(400, detail="Use the proxy-binding endpoint for binding changes")
    account = _require_crawler_account(account_id, principal, permission="manage")
    from backend.task_admission.resources import account_lease
    with account_lease(account["platform"], account_id, account_store=crawler_account_store) as acquired:
        if not acquired:
            raise HTTPException(409, detail="账号正在采集或登录，请等待结束后再修改。")
        result = _update_idle_crawler_account(account_id, request)
        return {"item": _crawler_account_public_view(result["item"], principal)}


class CrawlerAccountProxyBindingRequest(BaseModel):
    proxy_id: str | None
    expected_binding_revision: int = Field(ge=0)


@app.patch("/api/crawler-accounts/{account_id}/proxy-binding")
def update_crawler_account_proxy_binding(account_id: str, request: CrawlerAccountProxyBindingRequest,
                                        principal: Principal = Depends(principal_provider)):
    account = _require_crawler_account(account_id, principal, permission="manage")
    if request.proxy_id:
        _require_crawler_proxy(request.proxy_id, principal)
    from backend.task_admission.resources import account_lease
    with account_lease(account["platform"], account_id, account_store=crawler_account_store) as acquired:
        if not acquired:
            raise HTTPException(409, detail="PROXY_BUSY")
        try:
            if request.proxy_id:
                item = _crawler_proxy_store().bind(account_id, request.proxy_id, expected_binding_revision=request.expected_binding_revision)
            else:
                item = _crawler_proxy_store().unbind(account_id, expected_binding_revision=request.expected_binding_revision)
        except (ValueError, CollectionRouteError) as exc:
            raise _proxy_http_error(exc) from exc
    return {"item": _crawler_account_public_view(item, principal)}


def _update_idle_crawler_account(account_id, request):
    try:
        item = crawler_account_store.update(
            account_id,
            display_name=request.display_name,
            platform_account_id=request.platform_account_id,
            status=request.status,
        )
    except (ValueError, CollectionRouteError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not item:
        raise HTTPException(status_code=404, detail="Crawler account not found")
    return {"item": item}


@app.delete("/api/crawler-accounts/{account_id}", status_code=204)
def delete_crawler_account(
    account_id: str, principal: Principal = Depends(principal_provider)
):
    account = _require_crawler_account(account_id, principal, permission="manage")
    from backend.task_admission.resources import account_lease
    with account_lease(account["platform"], account_id, account_store=crawler_account_store) as acquired:
        if not acquired:
            raise HTTPException(409, detail="账号正在采集或登录，请等待结束后再删除。")
        try:
            deleted = crawler_account_store.delete(account_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not deleted:
            raise HTTPException(status_code=404, detail="Crawler account not found")
        if _authz_enabled():
            auth_store.unregister_crawler_account(account_id)


crawler_login_v2_manager = CrawlerLoginV2Manager()
app.include_router(
    create_login_v2_router(
        crawler_login_v2_manager,
        principal_provider=principal_provider,
        auth_store=auth_store,
        require_account=_require_crawler_account,
        auth_required=_authz_enabled,
        cookie_name=settings.app_auth_cookie_name,
        allowed_origins=lambda: settings.crawler_login_v2_origins,
    )
)


@app.post("/api/crawler-accounts/{account_id}/login-sessions", status_code=201)
async def start_crawler_account_login(
    account_id: str,
    response: Response,
    request: Request,
    principal: Principal = Depends(principal_provider),
):
    account = _require_crawler_account(account_id, principal, permission="manage")
    using_v2 = False
    try:
        body = await request.json() if await request.body() else {}
        if not isinstance(body, dict) or set(body) - {
            "supported_protocols",
            "intent",
            "source_operation_id",
            "browser_mode",
            "migration_id",
        }:
            raise LoginV2Error("INVALID_LOGIN_OPTIONS", status=400)
        migration_id = body.get("migration_id")
        if migration_id is not None and (not isinstance(migration_id, str) or not migration_id.strip() or len(migration_id) > 128):
            raise LoginV2Error("INVALID_MIGRATION_ID", status=400)
        if migration_id and account["platform"] != "dy":
            raise LoginV2Error("MIGRATION_REQUIRES_DY_V2", status=400)
        protocols = body.get("supported_protocols", [1])
        if not isinstance(protocols, list) or any(
            type(p) is not int or p not in (1, 2) for p in protocols
        ):
            raise LoginV2Error("INVALID_PROTOCOLS", status=400)
        if (
            account["platform"] == "dy"
            and settings.crawler_login_v2_enabled
            and 2 in protocols
        ):
            if any(
                s.status
                in {"starting", "waiting_scan", "scanned", "interactive", "finalizing"}
                for s in crawler_account_login_manager._sessions.values()
            ):
                raise LoginV2Error("ACCOUNT_BUSY")
            using_v2 = True
            raw_cookie = request.cookies.get(settings.app_auth_cookie_name, "")

            def authorize():
                current = (
                    auth_store.authenticate_session(raw_cookie)
                    if _authz_enabled()
                    else principal_provider()
                )
                if (
                    current.id != principal.id
                    or current.session_id != principal.session_id
                ):
                    raise LoginV2Error("SESSION_REPLACED", status=401)
                return _require_crawler_account(
                    account_id, current, permission="manage"
                )

            try:
                session, created = crawler_login_v2_manager.start(
                    account,
                    user_id=principal.id,
                    app_session_id=principal.session_id or "local",
                    owner_token=request.headers.get("x-login-token", ""),
                    request_key=request.headers.get("idempotency-key", ""),
                    intent=body.get("intent", "check_or_login"),
                    source_operation_id=body.get("source_operation_id"),
                    browser_mode=body.get("browser_mode", "default"),
                    authorize=authorize,
                    **({"migration_id": migration_id} if migration_id else {}),
                )
            except CollectionRouteError as exc:
                status = 409 if exc.code in {"PROXY_BUSY", "PROXY_REVISION_MISMATCH"} else 503
                raise login_v2_http_error(LoginV2Error(exc.code, status=status)) from exc
            except (RuntimeError, OSError) as exc:
                raise login_v2_http_error(LoginV2Error("BROWSER_START_FAILED", status=503)) from exc
            response.status_code = 201 if created else 200
        else:
            if migration_id:
                raise LoginV2Error("MIGRATION_REQUIRES_DY_V2", status=400)
            if body.get("intent") == "recover":
                raise LoginV2Error("RECOVERY_REQUIRES_V2", status=400)
            if 1 not in protocols:
                raise LoginV2Error("PROTOCOL_NOT_AVAILABLE", status=409)
            if any(
                s.snapshot["phase"] not in {"done", "failed", "expired", "cancelled"}
                for s in crawler_login_v2_manager.sessions.values()
            ):
                raise LoginV2Error("ACCOUNT_BUSY")
            session = crawler_account_login_manager.start(
                account,
                request.headers.get("x-login-token", ""),
                owner_user_id=principal.id if _authz_enabled() else "",
                owner_is_admin=False,
            )
    except LoginV2Error as exc:
        raise login_v2_http_error(exc) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        if using_v2:
            raise login_v2_http_error(exc) from exc
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    response.headers["Cache-Control"] = "no-store"
    return {"item": session}


@app.get("/api/crawler-account-login-sessions/{session_id}")
def get_crawler_account_login(
    session_id: str,
    response: Response,
    request: Request,
    principal: Principal = Depends(principal_provider),
):
    if crawler_login_v2_manager.owns(session_id):
        try:
            _require_crawler_account(
                crawler_login_v2_manager.account_id(session_id),
                principal,
                permission="manage",
            )
            response.headers["Cache-Control"] = "no-store"
            return {
                "item": crawler_login_v2_manager.get(
                    session_id,
                    user_id=principal.id,
                    app_session_id=principal.session_id or "local",
                    owner_token=request.headers.get("x-login-token", ""),
                )
            }
        except ValueError as exc:
            raise login_v2_http_error(exc) from exc
    try:
        session = crawler_account_login_manager.get(
            session_id,
            request.headers.get("x-login-token", ""),
            owner_user_id=principal.id if _authz_enabled() else "",
            owner_is_admin=False,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if not session:
        raise HTTPException(status_code=404, detail="Login session not found")
    response.headers["Cache-Control"] = "no-store"
    return {"item": session}


@app.delete("/api/crawler-account-login-sessions/{session_id}", status_code=204)
def cancel_crawler_account_login(
    session_id: str,
    request: Request,
    principal: Principal = Depends(principal_provider),
):
    if crawler_login_v2_manager.owns(session_id):
        from fastapi.responses import JSONResponse

        try:
            _require_crawler_account(
                crawler_login_v2_manager.account_id(session_id),
                principal,
                permission="manage",
            )
            result = crawler_login_v2_manager.cancel(
                session_id,
                user_id=principal.id,
                app_session_id=principal.session_id or "local",
                owner_token=request.headers.get("x-login-token", ""),
            )
            return JSONResponse({"item": result}, headers={"Cache-Control": "no-store"})
        except ValueError as exc:
            raise login_v2_http_error(exc) from exc
    try:
        cancelled = crawler_account_login_manager.cancel(
            session_id,
            request.headers.get("x-login-token", ""),
            owner_user_id=principal.id if _authz_enabled() else "",
            owner_is_admin=False,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if not cancelled:
        raise HTTPException(status_code=404, detail="Login session not found")


@app.get("/api/crawler-account-login-sessions/{session_id}/frame")
def get_crawler_login_frame(
    session_id: str,
    request: Request,
    after: int = 0,
    principal: Principal = Depends(principal_provider),
):
    if crawler_login_v2_manager.owns(session_id):
        _require_crawler_account(
            crawler_login_v2_manager.account_id(session_id),
            principal,
            permission="manage",
        )
        raise HTTPException(
            409, detail={"code": "V2_STREAM_REQUIRED", "message": "此登录使用实时连接"}
        )
    try:
        frame, sequence = crawler_account_login_manager.get_frame(
            session_id,
            request.headers.get("x-login-token", ""),
            after,
            owner_user_id=principal.id if _authz_enabled() else "",
            owner_is_admin=False,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=410, detail=str(exc)) from exc
    return Response(
        content=frame,
        status_code=200 if frame else 204,
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store", "X-Frame-Sequence": str(sequence)},
    )


@app.post("/api/crawler-account-login-sessions/{session_id}/input", status_code=204)
def send_crawler_login_input(
    session_id: str,
    request: Request,
    event: dict,
    principal: Principal = Depends(principal_provider),
):
    if crawler_login_v2_manager.owns(session_id):
        _require_crawler_account(
            crawler_login_v2_manager.account_id(session_id),
            principal,
            permission="manage",
        )
        raise HTTPException(
            409, detail={"code": "V2_STREAM_REQUIRED", "message": "此登录使用实时连接"}
        )
    try:
        crawler_account_login_manager.send_input(
            session_id,
            request.headers.get("x-login-token", ""),
            event,
            owner_user_id=principal.id if _authz_enabled() else "",
            owner_is_admin=False,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

@app.get("/api/monitored-users")
def list_monitored_users(principal: Principal = Depends(principal_provider)):
    owner = None if not _authz_enabled() or principal.is_admin else principal.id
    return {"items": job_store.list_monitored_users(owner_user_id=owner)}


@app.get("/api/monitored-user-folders")
def list_monitored_user_folders(source_job_id: str = "", principal: Principal = Depends(principal_provider)):
    owner, grants = _job_list_scope(principal)
    if source_job_id:
        _require_job(source_job_id, principal)
    return job_store.list_monitored_user_folders(
        owner=principal.id if source_job_id else owner, principal_id=principal.id,
        job_owner=owner, granted_jobs=grants, source_job_id=source_job_id,
    )


@app.get("/api/comment-risk-users", response_model=CommentRiskUserListResponse)
def list_comment_risk_users(principal: Principal = Depends(principal_provider)):
    owner, grants = _job_list_scope(principal)
    return {
        "items": audit_result_store.list_comment_risk_users(
            owner_user_id=owner,
            granted_job_ids=grants,
        )
    }


@app.post("/api/monitored-users/from-audit-result")
def create_monitored_user_from_audit_result(
    request: MonitoredUserFromAuditResultRequest,
    principal: Principal = Depends(principal_provider),
):
    result = _require_result(request.audit_result_id, principal)
    try:
        item = job_store.upsert_monitored_user_from_audit_result(
            result, owner_user_id=principal.id, topic_title=request.topic_title
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    folder = item.pop("folder")
    return {"item": item, "folder": folder}


@app.post("/api/monitored-users/comment-relation")
def create_comment_user_relation(
    request: CommentUserRelationRequest,
    principal: Principal = Depends(principal_provider),
):
    relation_context = normalize_relation_context(request.relation_context)
    if not relation_context:
        raise HTTPException(status_code=400, detail="relation_context is required")
    parent_result = _require_result(relation_context["parent_audit_result_id"], principal)
    try:
        relation = job_store.upsert_comment_user_relation(
            analysis_job_id="",
            relation_context=relation_context,
            parent_audit_result=parent_result,
            owner_user_id=principal.id,
            topic_title=request.topic_title,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    folder = relation.pop("folder")
    return {"relation": relation, "folder": folder, "monitored_user_id": relation["monitored_user_id"]}


def _policy_resources_visible(policy: dict, principal: Principal) -> bool:
    # Legacy policies may refer to personal libraries/revisions. They must not
    # become a back door for discovering another user's formal resources.
    try:
        for config in (policy.get('config') or {}, policy.get('published_config') or {}):
            for resource_id in config.get('library_ids') or []:
                _require_lexicon_access(resource_id, principal)
            if config.get('ruleset_revision_id'):
                ruleset_service.get_published(config['ruleset_revision_id'], principal=principal)
        return True
    except (HTTPException, RuleSetNotFoundError, RuleSetRevisionNotFoundError):
        return False


@app.get("/api/audit-policies")
def list_audit_policies(include_drafts: bool = True, principal: Principal = Depends(principal_provider)):
    return {"items": [p for p in audit_policy_store.list(include_drafts=include_drafts)
                      if _policy_resources_visible(p, principal)]}


@app.get("/api/audit-policies/{policy_id}")
def get_audit_policy(policy_id: str, principal: Principal = Depends(principal_provider)):
    policy = audit_policy_store.get(policy_id)
    if not policy or not _policy_resources_visible(policy, principal):
        raise HTTPException(status_code=404, detail="Audit policy not found")
    return policy


@app.post("/api/audit-policies")
def create_audit_policy(
    request: AuditPolicyRequest,
    principal: Principal = Depends(principal_provider),
):
    _require_admin(principal)
    config = dict(request.config or {})
    if not config:
        config = {
            "library_ids": request.library_ids,
            "ruleset_revision_id": request.ruleset_revision_id,
            "capabilities": request.capabilities,
            "scoring_template": request.scoring_template,
            "rule_snapshot": request.rule_snapshot,
        }
    validate_audit_policy_ruleset_reference(config)
    try:
        return audit_policy_store.create(
            name=request.name,
            description=request.description,
            config=config,
        )
    except AuditPolicyLibraryReferenceConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.patch("/api/audit-policies/{policy_id}")
def update_audit_policy(
    policy_id: str,
    request: AuditPolicyRequest,
    principal: Principal = Depends(principal_provider),
):
    _require_admin(principal)
    existing = audit_policy_store.get(policy_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Audit policy not found")
    config = dict(request.config or {})
    if not config:
        config = {
            "library_ids": request.library_ids,
            "ruleset_revision_id": request.ruleset_revision_id,
            "capabilities": request.capabilities,
            "scoring_template": request.scoring_template,
            "rule_snapshot": request.rule_snapshot,
        }
    try:
        validate_audit_policy_ruleset_reference(config or existing.get("config") or {})
        return audit_policy_store.update(
            policy_id,
            name=request.name or existing.get("name"),
            description=request.description if request.description else existing.get("description", ""),
            config=config or existing.get("config") or {},
        )
    except AuditPolicyLibraryReferenceConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except KeyError:
        raise HTTPException(status_code=404, detail="Audit policy not found")


@app.post("/api/audit-policies/{policy_id}/publish")
def publish_audit_policy(
    policy_id: str, principal: Principal = Depends(principal_provider)
):
    _require_admin(principal)
    policy = audit_policy_store.get(policy_id)
    if not policy:
        raise HTTPException(status_code=404, detail="Audit policy not found")
    expected_draft_hash = audit_policy_store.draft_hash(policy)
    validate_audit_policy_ruleset_reference(policy.get("config") or {})
    try:
        return audit_policy_store.publish(
            policy_id,
            expected_draft_hash=expected_draft_hash,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Audit policy not found")
    except AuditPolicyLibraryReferenceConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except AuditPolicyRevisionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.delete("/api/audit-policies/{policy_id}")
def delete_audit_policy(
    policy_id: str, principal: Principal = Depends(principal_provider)
):
    _require_admin(principal)
    try:
        policy = audit_policy_store.delete(policy_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Audit policy not found")
    return {"ok": True, "id": policy_id, "policy": policy}


@app.get("/api/lexicons")
def list_lexicons(principal: Principal = Depends(principal_provider)):
    return {"categories": lexicon_store.list_categories(principal=principal)}


def _require_lexicon_access(category_id, principal, *, write=False, keyword_id=None):
    from .resource_management.ownership import require_lexicon
    from .resource_management.contracts import ResourceError
    with lexicon_store._connect() as conn:
        if keyword_id is not None:
            row = conn.execute('SELECT category_id FROM lexicon_keywords WHERE id=?', (keyword_id,)).fetchone()
            if row is None:
                raise HTTPException(404, detail='Keyword not found')
            category_id = row[0]
        try:
            require_lexicon(conn, category_id, principal, write=write)
        except ResourceError as exc:
            raise HTTPException(403 if exc.code == 'RESOURCE_FORBIDDEN' else 404,
                                detail={'code': exc.code, 'message': str(exc)}) from exc


@app.post("/api/lexicons")
def create_lexicon_category(
    request: LexiconCategoryRequest,
    principal: Principal = Depends(principal_provider),
):
    if request.id:
        with lexicon_store._connect() as conn:
            exists = conn.execute('SELECT 1 FROM lexicon_categories WHERE id=?', (request.id,)).fetchone()
        if exists:
            _require_lexicon_access(request.id, principal, write=True)
    try:
        category = lexicon_store.upsert_category(
            category_id=request.id,
            title=request.title,
            risk_label=request.risk_label,
            description=request.description,
            terms=request.terms,
            platform_keywords=request.platform_keywords,
            platform_tags=request.platform_tags,
            entries=request.entries,
            owner_id=principal.id,
            principal=principal,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"category": category, "categories": lexicon_store.list_categories(principal=principal)}


@app.patch("/api/lexicons/{category_id}")
def update_lexicon_category(
    category_id: str,
    request: LexiconCategoryRequest,
    principal: Principal = Depends(principal_provider),
):
    _require_lexicon_access(category_id, principal, write=True)
    try:
        from .resource_management.legacy_lexicon import save_editor
        from .resource_management.contracts import ResourceError
        if request.entries is None:
            raise ResourceError('请通过完整词库编辑接口提交内容。', code='RESOURCE_VERSION_REQUIRED')
        category = save_editor(lexicon_store, category_id, request.title, request.risk_label, request.entries, request.expected_version, principal=principal, description=request.description)

    except KeyError:
        raise HTTPException(status_code=404, detail="Lexicon category not found")
    except ValueError as exc:
        code = getattr(exc, 'code', '')
        raise HTTPException(status_code=428 if code == 'RESOURCE_VERSION_REQUIRED' else 409 if 'CONFLICT' in code else 400, detail={'code':code,'message':str(exc)})
    return {"category": category, "categories": lexicon_store.list_categories(principal=principal)}


@app.delete("/api/lexicons/{category_id}")
def delete_lexicon_category(
    category_id: str, principal: Principal = Depends(principal_provider)
):
    _require_lexicon_access(category_id, principal, write=True)
    try:
        category = lexicon_store.delete_category_atomically(category_id, principal=principal)
    except KeyError:
        raise HTTPException(status_code=404, detail="Lexicon category not found")
    except LexiconCategoryReferenceConflictError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "message": (
                    "Lexicon category is referenced by Draft or Published AuditPolicy; "
                    "update and publish those policies before deleting it"
                ),
                "policy_references": exc.references,
            },
        ) from exc
    return {
        "ok": True,
        "id": category_id,
        "category": category,
        "affected_policy_count": 0,
        "categories": lexicon_store.list_categories(principal=principal),
    }


@app.post("/api/lexicon-keywords")
def create_lexicon_keyword(
    request: LexiconKeywordRequest,
    principal: Principal = Depends(principal_provider),
):
    _require_lexicon_access(request.category_id, principal, write=True)
    try:
        keyword = lexicon_store.add_keyword(
            principal=principal,
            category_id=request.category_id,
            keyword=request.keyword,
            match_type=request.match_type,
            platform=request.platform,
            risk_level=request.risk_level,
            enabled=request.enabled,
            note=request.note,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Lexicon category not found")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"keyword": keyword, "categories": lexicon_store.list_categories(principal=principal)}


@app.patch("/api/lexicon-keywords/{keyword_id}")
def update_lexicon_keyword(
    keyword_id: int,
    request: LexiconKeywordRequest,
    principal: Principal = Depends(principal_provider),
):
    _require_lexicon_access(None, principal, write=True, keyword_id=keyword_id)
    payload = request.dict(exclude_unset=True)
    payload.pop("category_id", None)
    try:
        keyword = lexicon_store.update_keyword(keyword_id, principal=principal, **payload)
    except KeyError:
        raise HTTPException(status_code=404, detail="Lexicon keyword not found")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"keyword": keyword, "categories": lexicon_store.list_categories(principal=principal)}


@app.delete("/api/lexicon-keywords/{keyword_id}")
def delete_lexicon_keyword(
    keyword_id: int, principal: Principal = Depends(principal_provider)
):
    _require_lexicon_access(None, principal, write=True, keyword_id=keyword_id)
    try:
        lexicon_store.delete_keyword(keyword_id, principal=principal)
    except KeyError:
        raise HTTPException(status_code=404, detail="Lexicon keyword not found")
    return {"ok": True, "categories": lexicon_store.list_categories(principal=principal)}


@app.put("/api/lexicons/{category_id}/prompt-profile")
def update_lexicon_prompt_profile(
    category_id: str,
    request: LexiconPromptProfileRequest,
    principal: Principal = Depends(principal_provider),
):
    _require_lexicon_access(category_id, principal, write=True)
    try:
        profile = lexicon_store.update_prompt_profile(
            category_id,
            principal=principal,
            image_prompt=request.image_prompt,
            frame_prompt=request.frame_prompt,
            fusion_prompt_template=request.fusion_prompt_template,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Lexicon category not found")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"prompt_profile": profile, "categories": lexicon_store.list_categories(principal=principal)}


@app.post("/api/lexicons/{category_id}/prompt-profile/reset")
def reset_lexicon_prompt_profile(
    category_id: str, principal: Principal = Depends(principal_provider)
):
    _require_lexicon_access(category_id, principal, write=True)
    try:
        profile = lexicon_store.reset_prompt_profile(category_id, principal=principal)
    except KeyError:
        raise HTTPException(status_code=404, detail="Lexicon category not found")
    return {"prompt_profile": profile, "categories": lexicon_store.list_categories(principal=principal)}


@app.get("/api/health/gpu")
def gpu_health():
    return {
        "qwen": {
            "base_url": settings.dashscope_base_url,
            "text_model": settings.qwen_text_model,
            "vl_model": settings.qwen_vl_model,
            "image_audit_model": settings.qwen_image_audit_model,
            "contact_sheet_model": settings.qwen_contact_sheet_model,
            "asr_translate_model": settings.asr_translate_model,
            "use_response_format": settings.qwen_use_response_format,
            "image_max_side": settings.vl_image_max_side,
            "image_quality": settings.vl_image_quality,
        },
        "asr": {
            "remote": settings.use_remote_asr,
            "remote_base_url": settings.remote_asr_base_url,
            "engine": settings.asr_engine,
            "language": settings.asr_language,
            "device": settings.asr_device,
            "compute_type": settings.asr_compute_type,
            "dolphin_model": settings.dolphin_model,
            "dolphin_lang_sym": settings.dolphin_lang_sym,
            "dolphin_region_sym": settings.dolphin_region_sym,
            "dolphin_word_timestamp": settings.dolphin_word_timestamp,
            "dolphin_predict_time": settings.dolphin_predict_time,
            "use_remote_mms_asr": settings.use_remote_mms_asr,
            "remote_mms_asr_base_url": settings.remote_mms_asr_base_url,
            "mms_model": settings.mms_model,
            "mms_target_lang": settings.mms_target_lang,
            "translate_engine": settings.asr_translate_engine,
        },
        "whisper": {
            "model": settings.whisper_model,
            "device": settings.whisper_device,
            "compute_type": settings.whisper_compute_type,
            "cpu_fallback": settings.whisper_cpu_fallback,
        },
        "translation": {
            "remote": settings.use_remote_translation,
            "remote_base_url": settings.remote_translation_base_url,
            "hymt_model": settings.hymt_model,
            "target_language": settings.hymt_target_language,
        },
        "ocr": {
            "enabled": settings.ocr_enabled,
            "remote": settings.use_remote_ocr,
            "remote_base_url": settings.remote_ocr_base_url,
            "engine": settings.ocr_engine,
            "concurrency": settings.ocr_concurrency,
            "language_hint": settings.ocr_language_hint,
            "sample_fps": settings.ocr_sample_fps,
            "video_max_frames": settings.video_ocr_max_frames,
            "paddle_device": settings.ocr_paddle_device,
            "paddle_pipeline_version": settings.ocr_paddle_pipeline_version,
            "paddle_prompt_label": settings.ocr_paddle_prompt_label,
            "paddle_prompt_preset": settings.ocr_paddle_prompt_preset,
            "paddle_prompt_compose": settings.ocr_paddle_prompt_compose,
        },
        "remote_inference": {
            "vlm": settings.use_remote_vlm,
            "llm": settings.use_remote_llm,
            "base_url": settings.remote_inference_base_url,
        },
    }


from backend.audit_agent.task_settings import TaskSettingsStore, TaskSettingsConflict, effective_parameters
from backend.investigation_creation.contracts import InvestigationTaskParameters


class TaskSettingsRequest(BaseModel):
    expected_revision: int = Field(ge=0)
    parameters: InvestigationTaskParameters


@app.get("/api/task-settings")
def get_task_settings():
    saved = TaskSettingsStore(job_store.db_path).get()
    return _task_settings_response(saved)


def _task_settings_response(saved):
    return {
        **saved,
        "max_post_limit": settings.investigation_max_posts,
        "max_comment_limit": settings.m3_comments_per_post,
        "effective_parameters": effective_parameters(saved["parameters"]).model_dump(mode="json"),
    }


@app.put("/api/task-settings")
def save_task_settings(
    request: TaskSettingsRequest,
    principal: Principal = Depends(principal_provider),
):
    _require_admin(principal)
    try:
        saved = TaskSettingsStore(job_store.db_path).save(
            request.parameters.model_dump(mode="json"), request.expected_revision)
        return _task_settings_response(saved)
    except TaskSettingsConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/jobs")
def create_job(
    request: CrawlRequest,
    background_tasks: BackgroundTasks,
    principal: Principal = Depends(principal_provider),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    raw_request_hash = hashlib.sha256(json.dumps(request.model_dump(mode="json"),sort_keys=True).encode()).hexdigest()
    # Preserve the callable service boundary used by maintenance scripts and
    # legacy tests when authentication is explicitly disabled. HTTP requests
    # always receive a real Principal from FastAPI dependency injection.
    if not isinstance(principal, Principal):
        if _authz_enabled():
            raise HTTPException(status_code=401, detail="authentication required")
        principal = LocalPrincipalProvider()()
    explicitly_selected_account = bool(
        str(request.crawler_account_id or "").strip()
    )
    if request.run_crawler:
        # 采集与分析设置是唯一来源（未保存时为代码默认值）；请求里的数量、评论、并发、账号等一律不生效。
        effective = effective_parameters(TaskSettingsStore(job_store.db_path).get()["parameters"])
        request = CrawlRequest.model_validate({
            **request.model_dump(), **effective.model_dump(mode="json"),
            "crawler_account_id": effective.crawler_account_id,
            # 博主主页任务没有「每词」概念，本任务采集上限就是单任务总采集上限
            **({"max_notes": effective.max_total_notes} if request.crawl_mode == "creator" else {}),
        })
        if not request.crawler_account_id:
            account = next(
                (
                    item
                    for item in _authorized_crawler_accounts(principal)
                    if item.get("platform") == request.platform
                    and item.get("status") == "active"
                    and item.get("has_auth_state")
                    and not account_is_cooling_down(item)
                ),
                None,
            )
            if not account and _authz_enabled():
                raise HTTPException(
                    status_code=409,
                    detail="当前没有可用的公共或私有采集账号，请等待公共池资源或检查私有账号登录状态。",
                )
            if account:
                request.crawler_account_id = account["id"]
    if request.run_crawler and (
        request.max_notes > settings.investigation_max_posts
        or request.max_total_notes > settings.investigation_max_posts
    ):
        raise HTTPException(
            status_code=422,
            detail=(
                "采集数量超过当前新任务上限 "
                f"{settings.investigation_max_posts}；请调整后重试。"
            ),
        )
    requested_config = request.model_dump(
        include={
            "platform",
            "crawl_mode",
            "keyword",
            "keyword_source",
            "search_sort",
            "crawler_account_id",
            "creator_url",
            "start_page",
            "max_notes",
            "max_total_notes",
            "max_comments",
            "max_concurrency",
            "max_items_per_minute",
            "collect_comments",
            "get_sub_comment",
            "collect_media",
            "auto_analyze",
            "analyze_limit",
            "analysis_batch_size",
            "run_crawler",
            "source_output_id",
        },
        mode="json",
    )
    relation_context = normalize_relation_context(request.relation_context)
    provided_library_ids = [item for item in request.library_ids if str(item).strip()]
    provided_capabilities = [item for item in request.capabilities if str(item).strip()]
    provided_rule_snapshot = bool(request.rule_snapshot)
    force_composite = bool(provided_library_ids or provided_capabilities or provided_rule_snapshot)
    if request.platform not in SUPPORTED_PLATFORMS:
        raise HTTPException(status_code=400, detail=f"Unsupported platform: {request.platform}")
    if request.crawl_mode not in {"search", "creator"}:
        raise HTTPException(status_code=400, detail=f"Unsupported crawl_mode: {request.crawl_mode}")
    if request.keyword_source not in {"keyword", "lexicon"}:
        raise HTTPException(status_code=400, detail=f"Unsupported keyword_source: {request.keyword_source}")
    if relation_context and request.crawl_mode != "creator":
        raise HTTPException(status_code=400, detail="relation_context is only supported for creator jobs")
    request.lexicon_category = request.lexicon_category.strip() or "soft"
    relation_parent_result = relation_context_parent_result(relation_context)
    if relation_parent_result:
        _require_result(
            int(
                relation_parent_result.get("id")
                or relation_parent_result.get("audit_result_id")
                or 0
            ),
            principal,
        )
    revision_payload = None
    if request.policy_id:
        policy = audit_policy_store.get(request.policy_id)
        if not policy:
            raise HTTPException(status_code=404, detail="Audit policy not found")
        try:
            revision_payload = build_revision_payload_from_policy(policy)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"Lexicon category not found: {exc}")
        context = revision_payload["context"]
        force_composite = True
        request.keyword_source = "lexicon" if request.crawl_mode == "search" else "keyword"
    else:
        context = None
    try:
        context = context or prepare_prompt_context(
            library_ids=request.library_ids,
            lexicon_category=request.lexicon_category,
            capabilities=request.capabilities,
            scoring_template=request.scoring_template,
            rule_snapshot=request.rule_snapshot,
            force_composite=force_composite,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"Lexicon category not found: {exc}")
    request.library_ids = context["library_ids"]
    request.capabilities = context["capabilities"]
    request.scoring_template = context["scoring_template"]
    request.rule_snapshot = context["rule_snapshot"]
    request.prompt_profile_snapshot = context["prompt_profile_snapshot"]
    request.lexicon_category = request.library_ids[0] if request.library_ids else request.lexicon_category
    if request.crawl_mode != "search":
        request.keyword_source = "keyword"
        request.lexicon_keywords = []
    unused_search_terms: list[str] = []
    if request.run_crawler and request.crawl_mode == "search":
        if request.keyword_source == "lexicon":
            seen_keywords = set()
            keywords = []
            source_keywords = enabled_keywords_for_categories(request.library_ids)
            for keyword in source_keywords:
                cleaned = keyword.strip()
                if cleaned and cleaned not in seen_keywords:
                    seen_keywords.add(cleaned)
                    keywords.append(cleaned)
            if not keywords:
                raise HTTPException(status_code=400, detail="platform search keywords are required when keyword_source is lexicon")
            keywords, unused_search_terms = cap_search_terms(keywords)
            request.lexicon_keywords = keywords
            request.keyword = ",".join(keywords)
        elif not request.keyword.strip():
            raise HTTPException(status_code=400, detail="keyword is required when crawl_mode is search")
        else:
            keywords, unused_search_terms = cap_search_terms(
                [item.strip() for item in request.keyword.split(",") if item.strip()]
            )
            if unused_search_terms:
                request.keyword = ",".join(keywords)
    if request.run_crawler and request.crawl_mode == "creator":
        creator_ref = request.creator_url.strip() or request.creator_id.strip()
        request.creator_url = resolve_creator_url(
            request.platform,
            creator_ref,
            allow_legacy_id=not bool(request.creator_url.strip()),
        )
        request.creator_id = request.creator_url
        requested_config["creator_url"] = request.creator_url
        if (relation_context and str(relation_context.get("suspect_profile_url") or "").strip() == creator_ref):
            relation_context = {**relation_context, "suspect_profile_url": request.creator_url}
        relation_context = ensure_relation_context_matches_creator(relation_context, request.creator_url)
    if not request.run_crawler and not request.source_output_id:
        raise HTTPException(status_code=400, detail="source_output_id is required when run_crawler is false")
    if not request.run_crawler:
        _require_admin(principal)

    request.crawler_account_id = str(request.crawler_account_id or "").strip() or None
    if request.crawler_account_id and not explicitly_selected_account:
        configured_account = crawler_account_store.get(request.crawler_account_id)
        if (
            configured_account is None
            or (
                _authz_enabled()
                and not _can_use_crawler_account(principal, configured_account)
            )
        ):
            request.crawler_account_id = None
    if request.run_crawler and not request.crawler_account_id:
        request.crawler_account_id = next(
            (
                str(item["id"])
                for item in _authorized_crawler_accounts(principal)
                if item.get("platform") == request.platform
                and item.get("status") == "active"
                and item.get("has_auth_state")
                and not account_is_cooling_down(item)
            ),
            None,
        )
        if not request.crawler_account_id and _authz_enabled():
            raise HTTPException(
                status_code=409,
                detail="当前没有可用的公共或私有采集账号，请等待公共池资源，或添加并登录自己的私有账号。",
            )
    crawler_account = validate_crawler_account_for_job(
        request.crawler_account_id,
        request.platform,
        principal=principal,
    )
    keyword_count = len(
        [item for item in str(request.keyword or "").split(",") if item.strip()]
    ) if request.crawl_mode == "search" else 1
    planned_content_count = min(
        request.max_total_notes,
        keyword_count * request.max_notes,
    )
    effective_max_concurrency = min(
        request.max_concurrency,
        max(1, settings.crawler_max_concurrency),
    )
    effective_auto_analyze = bool(settings.auto_analyze_crawled_content)
    request.max_concurrency = effective_max_concurrency
    request.auto_analyze = effective_auto_analyze
    request.max_total_notes = planned_content_count
    request.analyze_limit = planned_content_count
    request.collect_comments = bool(request.collect_comments)
    if not request.collect_comments:
        request.max_comments = 0
        request.get_sub_comment = False
    effective_config = {
        **requested_config,
        "keyword": request.keyword,
        "keyword_source": request.keyword_source,
        "keyword_count": keyword_count,
        **({"search_terms_max": search_terms_max(), "unused_search_terms": unused_search_terms}
           if unused_search_terms else {}),
        "max_notes": request.max_notes,
        "max_total_notes": planned_content_count,
        "estimated_max_total": planned_content_count,
        "max_concurrency": effective_max_concurrency,
        "collect_comments": request.collect_comments,
        "max_comments": request.max_comments,
        "get_sub_comment": request.get_sub_comment,
        "collect_media": request.collect_media,
        "auto_analyze": effective_auto_analyze,
        "analyze_limit": request.analyze_limit,
    }

    job_kwargs = dict(
        platform=request.platform,
        crawler_account_id=request.crawler_account_id,
        crawler_account_display_name=(crawler_account or {}).get("display_name", ""),
        display_name=request.display_name.strip(),
        crawl_mode=request.crawl_mode,
        keyword=request.keyword,
        search_sort=request.search_sort,
        keyword_source=request.keyword_source,
        lexicon_category=request.lexicon_category,
        library_ids=request.library_ids,
        capabilities=request.capabilities,
        scoring_template=request.scoring_template,
        rule_snapshot=request.rule_snapshot,
        lexicon_keywords=request.lexicon_keywords,
        creator_url=request.creator_url,
        creator_id=request.creator_id,
        start_page=request.start_page,
        max_notes=request.max_notes,
        max_total_notes=request.max_total_notes,
        max_comments=request.max_comments,
        max_concurrency=request.max_concurrency,
        max_items_per_minute=request.max_items_per_minute,
        get_sub_comment=request.get_sub_comment,
        auto_analyze=request.auto_analyze,
        analyze_limit=request.analyze_limit,
        run_crawler=request.run_crawler,
        source_output_id=request.source_output_id,
        analysis_batch_size=request.analysis_batch_size,
        prompt_profile_snapshot=request.prompt_profile_snapshot,
        requested_config=requested_config,
        effective_config=effective_config,
    )
    if _authz_enabled():
        from uuid import uuid4
        from backend.task_admission.legacy import materialize
        if not isinstance(idempotency_key,str) or not idempotency_key.strip():
            raise HTTPException(400,detail={"code":"IDEMPOTENCY_KEY_REQUIRED","message":"提交任务需要请求标识。"})
        if revision_payload is None:
            revision_payload = build_audit_config_revision_payload(
                source_policy_id="",source_policy_name="自定义审核配置",source_policy_version="",
                library_ids=request.library_ids,lexicon_category=request.lexicon_category,
                capabilities=request.capabilities,scoring_template=request.scoring_template,
                rule_snapshot=request.rule_snapshot,force_composite=force_composite)
        task_id = "legacy:" + uuid4().hex
        job_id = "job-" + uuid4().hex
        row = investigation_creation_store.admission.enqueue(
            owner=principal.id,task_id=task_id,kind="legacy",key="job:"+idempotency_key,
            job_id=job_id,request_hash=raw_request_hash,
            payload={"request":request.model_dump(mode="json"),"job":job_kwargs,
                     "revision":revision_payload,"crawler_account_id":request.crawler_account_id,
                     "relation_context":relation_context,"relation_parent_result":relation_parent_result})
        job = materialize(row,job_store,audit_config_revision_store)
        return enrich_job(job)
    job = job_store.create(owner_user_id=principal.id,**job_kwargs)

    if revision_payload is None:
        revision_payload = build_audit_config_revision_payload(
            source_policy_id="",
            source_policy_name="自定义审核配置",
            source_policy_version="",
            library_ids=request.library_ids,
            lexicon_category=request.lexicon_category,
            capabilities=request.capabilities,
            scoring_template=request.scoring_template,
            rule_snapshot=request.rule_snapshot,
            force_composite=force_composite,
        )
    revision = create_revision_from_payload(
        job["id"],
        revision_payload,
        created_by="api",
    )
    job_store.log(
        job["id"],
        f"生成任务审核配置 Revision {revision.get('version')}：{revision.get('source_policy_name') or '自定义审核配置'}",
        stage="configuration",
    )
    job_store.log(
        job["id"],
        (
            f"执行参数已冻结：每关键词最多 {request.max_notes} 条，"
            f"单任务总量最多 {effective_config['estimated_max_total']} 条，"
            f"每帖评论 {request.max_comments} 条，并发 {request.max_concurrency}，"
            f"图片与视频采集及审核 {'开启' if request.collect_media else '关闭'}，"
            f"自动分析 {'开启' if request.auto_analyze else '关闭'}"
        ),
        stage="configuration",
    )
    if crawler_account:
        job_store.log(
            job["id"],
            f"已选择可用的 {request.platform} 采集账号",
            stage="account",
        )
    if relation_context and relation_parent_result:
        relation = job_store.upsert_comment_user_relation(
            analysis_job_id=job["id"],
            relation_context=relation_context,
            parent_audit_result=relation_parent_result,
            owner_user_id=principal.id,
        )
        if relation:
            job_store.log(
                job["id"],
                "已写入重点用户与疑似关联账号关系，任务创建成功后标记为已创建分析任务。",
            )
    pipeline = AuditPipeline(job_id=job["id"])
    background_tasks.add_task(pipeline.run, request)
    return enrich_job(job_store.get(job["id"]) or job)


@app.post("/api/local-video-jobs")
async def create_local_video_job(
    background_tasks: BackgroundTasks,
    video: UploadFile = File(...),
    title: str = Form(""),
    desc: str = Form(""),
    display_name: str = Form(""),
    library_ids: str = Form(""),
    capabilities: str = Form(""),
    scoring_template: str = Form("balanced"),
    rule_snapshot: str = Form(""),
    policy_id: str = Form(""),
    principal: Principal = Depends(principal_provider),
):
    suffix = Path(video.filename or "video.mp4").suffix.lower()
    if suffix not in {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm"}:
        raise HTTPException(status_code=400, detail="Unsupported video file type")

    parsed_library_ids = parse_form_list(library_ids)
    parsed_capabilities = parse_form_list(capabilities)
    parsed_rule_snapshot = parse_form_dict(rule_snapshot)
    force_composite = bool(parsed_library_ids or parsed_capabilities or parsed_rule_snapshot)
    revision_payload = None
    try:
        if policy_id:
            policy = audit_policy_store.get(policy_id)
            if not policy:
                raise HTTPException(status_code=404, detail="Audit policy not found")
            revision_payload = build_revision_payload_from_policy(policy)
            context = revision_payload["context"]
            force_composite = True
        else:
            context = prepare_prompt_context(
                library_ids=parsed_library_ids,
                lexicon_category="soft",
                capabilities=parsed_capabilities,
                scoring_template=scoring_template,
                rule_snapshot=parsed_rule_snapshot,
                force_composite=force_composite,
            )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"Lexicon category not found: {exc}")
    primary_category = context["library_ids"][0] if context["library_ids"] else "soft"

    job = job_store.create(
        owner_user_id=principal.id,
        platform="local",
        display_name=display_name.strip() or title or video.filename or "本地视频审核",
        keyword=title or video.filename or "local video",
        lexicon_category=primary_category,
        library_ids=context["library_ids"],
        capabilities=context["capabilities"],
        scoring_template=context["scoring_template"],
        rule_snapshot=context["rule_snapshot"],
        prompt_profile_snapshot=context["prompt_profile_snapshot"],
        run_crawler=False,
        source_output_id=None,
        analyze_limit=1,
        analysis_batch_size=1,
        input_type="local_video",
        input_filename=video.filename,
    )
    if revision_payload is None:
        revision_payload = build_audit_config_revision_payload(
            source_policy_id="",
            source_policy_name="自定义审核配置",
            source_policy_version="",
            library_ids=context["library_ids"],
            lexicon_category=primary_category,
            capabilities=context["capabilities"],
            scoring_template=context["scoring_template"],
            rule_snapshot=context["rule_snapshot"],
            force_composite=force_composite,
        )
    revision = create_revision_from_payload(
        job["id"],
        revision_payload,
        created_by="api",
    )
    job_store.log(
        job["id"],
        f"生成任务审核配置 Revision {revision.get('version')}：{revision.get('source_policy_name') or '自定义审核配置'}",
    )
    upload_dir = settings.outputs_dir / job["id"] / "uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    video_path = upload_dir / f"input{suffix}"
    with video_path.open("wb") as f:
        while chunk := await video.read(1024 * 1024):
            f.write(chunk)

    pipeline = AuditPipeline(job_id=job["id"])
    background_tasks.add_task(pipeline.run_local_video, video_path, title, desc)
    return enrich_job(job_store.get(job["id"]) or job)


@app.get("/api/jobs")
def list_jobs(principal: Principal = Depends(principal_provider)):
    owner, grants = _job_list_scope(principal)
    jobs = job_store.list_summaries(owner_user_id=owner, granted_job_ids=grants)
    # Only authorized jobs enter the aggregate; preview pagination never limits it.
    summaries = audit_result_store.risk_summaries_for_jobs(job["id"] for job in jobs)
    investigations = investigation_creation_conversation_service.job_investigations(
        (job["id"] for job in jobs), principal=principal,
    )
    result = []
    for job in jobs:
        enriched = enrich_job(job, risk_summary=summaries[job["id"]])
        if job["id"] in investigations:
            enriched["investigation"] = investigations[job["id"]]
        result.append(enriched)
    return result


@app.get("/api/job-policy-references")
def list_job_policy_references(
    principal: Principal = Depends(principal_provider),
):
    owner, grants = _job_list_scope(principal)
    return {
        "items": job_store.list_policy_references(
            owner_user_id=owner, granted_job_ids=grants
        )
    }


@app.get("/api/jobs/{job_id}")
def get_job(
    job_id: str, principal: Principal = Depends(principal_provider)
):
    _require_job(job_id, principal)
    enriched = enrich_job(job_store.get_summary(job_id))
    investigation = investigation_creation_conversation_service.job_investigations(
        (job_id,), principal=principal,
    ).get(job_id)
    if investigation:
        enriched["investigation"] = investigation
    return enriched


@app.get("/api/jobs/{job_id}/audit-config-revisions")
def list_job_audit_config_revisions(
    job_id: str, principal: Principal = Depends(principal_provider)
):
    _require_job(job_id, principal)
    return {"items": audit_config_revision_store.list_for_job(job_id)}


@app.get("/api/jobs/{job_id}/audit-config-revisions/{revision_id}")
def get_job_audit_config_revision(
    job_id: str,
    revision_id: str,
    principal: Principal = Depends(principal_provider),
):
    _require_job(job_id, principal)
    revision = audit_config_revision_store.get_for_job(job_id, revision_id)
    if not revision:
        raise HTTPException(status_code=404, detail="Audit config revision not found")
    return revision


@app.post("/api/jobs/{job_id}/audit-config-revisions")
def create_job_audit_config_revision(
    job_id: str,
    request: AuditConfigRevisionRequest,
    principal: Principal = Depends(principal_provider),
):
    job = _require_job(job_id, principal, permission="manage")
    if _authz_enabled() and investigation_creation_store.admission.for_task(job_id):
        raise HTTPException(409,detail="该任务配置已冻结，请创建新任务使用其他审核配置。")
    policy = audit_policy_store.get(request.policy_id)
    if not policy:
        raise HTTPException(status_code=404, detail="Audit policy not found")
    try:
        payload = build_revision_payload_from_policy(policy)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"Lexicon category not found: {exc}")
    revision = create_revision_from_payload(
        job_id,
        payload,
        created_by="api",
    )
    job_store.log(
        job_id,
        f"更新审核策略：Revision {revision.get('version')} · {revision.get('source_policy_name')} {revision.get('source_policy_version')}",
    )
    return {"job": enrich_job(job_store.get(job_id) or job), "revision": revision}


@app.post("/api/jobs/{job_id}/control")
def control_job(
    job_id: str,
    request: JobControlRequest,
    background_tasks: BackgroundTasks,
    principal: Principal = Depends(principal_provider),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    job = _require_job(job_id, principal, permission="manage")

    stats = ingestion_store.stats_for_task(job_id)
    actions = available_job_actions(job, stats)
    def check_geographic_recovery():
        if request.action == "resume_crawl":
            from backend.audit_agent.geographic_recovery import geographic_resume_message
            from backend.audit_agent.geographic_status import geographic_resume_blocker
            blocker = geographic_resume_blocker(job, job_store.db_path)
            if blocker:
                raise HTTPException(409, detail={"code": blocker, "message": geographic_resume_message(blocker)})

    if request.action in {'resume_crawl', 'resume_analysis', 'backfill_analysis', 'finish_collection'}:
        from backend.task_admission.execution import collection_recovery_protocol
        bound_run = investigation_creation_store.get_run_for_job(job_id)
        admission = investigation_creation_store.admission
        row = admission.for_task(bound_run.id) if bound_run and admission.enabled else None
        payload = json.loads(row['payload_json']) if row else {}
        marked = (row is not None and row['kind'] == 'investigation'
            and collection_recovery_protocol(payload) is not None)
        detail = (job.get('crawl_mode') == 'detail' or payload.get('crawl_mode') == 'detail'
            or (bound_run is not None and bound_run.confirmed_configuration.get('execution', {}).get('crawl_mode') == 'detail'))
        if detail and (not marked or payload.get('crawl_mode') != 'detail'):
            raise HTTPException(409, detail='单帖恢复合同无效，不能使用旧任务恢复入口。')
        upload = (job.get('crawl_mode') == 'upload' or payload.get('crawl_mode') == 'upload'
            or (bound_run is not None and bound_run.confirmed_configuration.get('execution', {}).get('crawl_mode') == 'upload'))
        if upload and request.action not in {'resume_analysis', 'backfill_analysis'}:
            raise HTTPException(409, detail='上传任务只能恢复分析。')
        if (marked and (_authz_enabled() or detail)) or upload:
            if not isinstance(idempotency_key, str) or not idempotency_key.strip():
                raise HTTPException(400, detail='恢复任务需要请求标识。')
            if request.action == 'resume_crawl' and (job.get('control') or {}).get('collection_finalized'):
                raise HTTPException(409, detail='采集已结束，不能继续采集。')
            if request.action == 'finish_collection' and int(stats.get('completed_analysis_count') or 0) < 1:
                raise HTTPException(409, detail='尚无可生成报告的已确认分析成果。')
            try:
                investigation_creation_store.enqueue_local_resume(job_id, action=request.action,
                    request_key=idempotency_key, analyze_limit=request.analyze_limit, owner=principal.id)
            except ValueError as exc:
                raise HTTPException(409, detail=str(exc)) from exc
            return {**enrich_job(job_store.get(job_id)), 'recovery_status': 'queued'}

    if _authz_enabled():
        admission = investigation_creation_store.admission
        row = admission.for_task(job_id)
        if row and row["quota_policy"] == "accepted_v2" and request.action != "stop_all" and (
            row["state"] != "RESERVED" or row["decision"] != "OPEN"
        ):
            raise AdmissionError("任务已结束或正在结束，不能继续操作。", code="TASK_ALREADY_ENDED")
        if request.action in {"resume_crawl","resume_analysis","backfill_analysis", "finish_collection"}:
            from backend.task_admission.legacy import enqueue_resume, replay_resume
            if isinstance(idempotency_key,str) and replay_resume(admission,job_id,owner=principal.id,
                    action=request.action,key=idempotency_key,analyze_limit=request.analyze_limit):
                return enrich_job(job)
            check_geographic_recovery()
            if request.action == "resume_crawl":
                crawl_request = crawl_request_from_job(job)
                preferred = ((job.get("control") or {}).get("execution_account") or {}).get("id") or crawl_request.crawler_account_id
                if preferred:
                    _require_crawler_account(str(preferred),principal,permission="use")
                if not _authorized_available_crawler_accounts(principal,crawl_request.platform, allow_stale=True):
                    raise HTTPException(
                        409,
                        detail="当前没有已登录且结束冷却的公共或私有采集账号，请等待公共池资源或检查私有账号状态。",
                    )
            if not isinstance(idempotency_key,str) or not idempotency_key.strip():
                raise HTTPException(400,detail={"code":"IDEMPOTENCY_KEY_REQUIRED","message":"恢复任务需要请求标识。"})
            if request.action == "finish_collection" and (not row or row["queue_state"] != "HELD"):
                raise HTTPException(409, detail="请等待采集停止后，再结束采集并生成报告。")
            if request.action != "backfill_analysis" and not actions.get(request.action):
                raise HTTPException(409,detail="当前任务状态不允许恢复。")
            enqueue_resume(admission,job,owner=principal.id,action=request.action,
                           key=idempotency_key,analyze_limit=request.analyze_limit)
            return {**enrich_job(job),"admission_status":"queued"}
        if request.action == "stop_all":
            admission.cancel(job_id, job["owner_user_id"], on_cancel=_signal_admission_stop)
            return enrich_job(job_store.get(job_id))

    bound_run = investigation_creation_store.get_run_for_job(job_id)
    if bound_run and request.action in {"resume_crawl", "resume_analysis", "backfill_analysis"}:
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            raise HTTPException(400, detail="恢复任务需要请求标识。")
        try:
            replay = investigation_creation_store.local_resume_replay(job_id, action=request.action,
                request_key=idempotency_key, analyze_limit=request.analyze_limit)
        except ValueError as exc:
            raise HTTPException(409, detail=str(exc)) from exc
        if replay:
            return {**enrich_job(job), "recovery_status": "accepted"}
        check_geographic_recovery()
        if not actions.get(request.action):
            raise HTTPException(409, detail="当前任务状态不允许恢复。")
        if request.action == "resume_analysis" and bound_run.status == RunStatus.RUNNING and bound_run.claim_token:
            if request.analyze_limit and request.analyze_limit != int(job.get("analyze_limit") or 0):
                raise HTTPException(409, detail="恢复不能修改已确认的分析数量。")
            job_store.update_control(job_id, analysis_paused=False, analysis_stop_requested=False)
            return enrich_job(job_store.get(job_id))
        if request.action == "resume_crawl":
            preferred = ((job.get("control") or {}).get("execution_account") or {}).get("id") or job.get("crawler_account_id")
            if preferred:
                _require_crawler_account(str(preferred), principal, permission="use")
            if preferred and not _authorized_available_crawler_accounts(principal, job["platform"], allow_stale=True):
                raise HTTPException(409, detail="当前没有已登录且结束冷却的采集账号。")
        try:
            investigation_creation_store.enqueue_local_resume(job_id, action=request.action,
                request_key=idempotency_key, analyze_limit=request.analyze_limit)
        except ValueError as exc:
            raise HTTPException(409, detail=str(exc)) from exc
        return {**enrich_job(job_store.get(job_id)), "recovery_status": "queued"}

    if bound_run and request.action in {"pause_crawl", "pause_analysis", "stop_analysis", "stop_all"}:
        if request.action != "stop_all" and not actions.get(request.action):
            raise HTTPException(409, detail="当前任务状态不允许暂停或停止该阶段。")
        def signal_stop(*, settled=False):
            if request.action == "stop_all":
                job_store.update_control(job_id, crawl_stop_requested=True, analysis_paused=False,
                    analysis_stop_requested=True, stop_all_requested=not settled)
                phase = "stopped" if settled else "stopping"
                job_store.update(job_id, status=phase, crawl_status=phase, analysis_status=phase)
            elif request.action == "pause_crawl":
                job_store.update_control(job_id, crawl_stop_requested=True)
                job_store.update(job_id, status="crawl_paused" if settled else "crawl_pausing",
                    crawl_status="stopped" if settled else "pausing")
            elif request.action == "pause_analysis":
                job_store.update_control(job_id, analysis_paused=True, analysis_stop_requested=False)
                job_store.update(job_id, status="analysis_paused" if settled else "analysis_pausing",
                    analysis_status="paused" if settled else "pausing")
            else:
                job_store.update_control(job_id, analysis_paused=False, analysis_stop_requested=True)
                job_store.update(job_id, status="analysis_stopped" if settled else "analysis_stopping",
                    analysis_status="stopped" if settled else "stopping")
        investigation_creation_store.cancel_queued_local_resume(job_id, action=request.action,
            signal=signal_stop, settle=lambda: signal_stop(settled=True))
        job_store.log(job_id, "收到控制指令：在安全检查点暂停或停止", stage="control")
        return enrich_job(job_store.get(job_id))
    check_geographic_recovery()
    if request.action == "finish_collection":
        raise HTTPException(409, detail="该任务未接入统一执行队列，暂不支持结束采集并生成报告。")
    if request.action == "pause_crawl":
        if not actions["pause_crawl"]:
            raise HTTPException(status_code=409, detail="当前任务状态不允许暂停采集")
        job_store.update_control(job_id, crawl_stop_requested=True)
        job_store.update(job_id, status="crawl_pausing", crawl_status="pausing")
        job_store.log(job_id, "收到控制指令：在安全检查点暂停采集", stage="control")
    elif request.action == "resume_crawl":
        if not actions["resume_crawl"]:
            raise HTTPException(status_code=409, detail="当前任务状态不允许继续采集")
        crawl_request = crawl_request_from_job(job)
        preferred_account_id = (
            ((job.get("control") or {}).get("execution_account") or {}).get("id")
            or crawl_request.crawler_account_id
        )
        if preferred_account_id:
            _require_crawler_account(
                str(preferred_account_id), principal, permission="use"
            )
        available_accounts = _authorized_available_crawler_accounts(
            principal, crawl_request.platform, allow_stale=True
        )
        if (_authz_enabled() or preferred_account_id) and not available_accounts:
            raise HTTPException(
                status_code=409,
                detail="当前没有已登录且结束冷却的公共或私有采集账号，请等待公共池资源或检查私有账号登录状态。",
            )
        bound_run = investigation_creation_store.get_run_for_job(job_id)
        if bound_run and bound_run.status == RunStatus.FAILED:
            failure = failure_from_job(job)
            if not investigation_creation_store.begin_recoverable_crawl_for_job(
                job_id,
                failure_code=str(failure.get("code") or ""),
                allowed_error_codes=RECOVERABLE_CRAWL_FAILURE_CODES,
            ):
                raise HTTPException(status_code=409, detail="该调查失败原因不支持继续采集")
        crawl_epoch = int((job.get("control") or {}).get("crawl_epoch") or 0) + 1
        job_store.update_control(
            job_id,
            crawl_stop_requested=False,
            stop_all_requested=False,
            crawl_epoch=crawl_epoch,
            failure={},
        )
        job_store.update(job_id, status="queued", crawl_status="queued", error="")
        job_store.log(job_id, "收到控制指令：从采集检查点继续", stage="control")
        pipeline = AuditPipeline(job_id=job_id)
        background_tasks.add_task(
            ResumeJobTask(job_id, pipeline.run).run,
            crawl_request,
            crawl_epoch,
        )
    elif request.action == "pause_analysis":
        if not actions["pause_analysis"]:
            raise HTTPException(status_code=409, detail="当前任务状态不允许暂停分析")
        job_store.update_control(job_id, analysis_paused=True, analysis_stop_requested=False)
        job_store.update(job_id, status="analysis_pausing", analysis_status="pausing")
        job_store.log(job_id, "收到控制指令：在当前内容完成后暂停分析", stage="control")
    elif request.action == "stop_analysis":
        if not actions["stop_analysis"]:
            raise HTTPException(status_code=409, detail="当前任务状态不允许停止分析")
        job_store.update_control(job_id, analysis_paused=False, analysis_stop_requested=True)
        job_store.update(job_id, status="analysis_stopping", analysis_status="stopping")
        job_store.log(job_id, "收到控制指令：安全停止分析，已完成内容不会重复", stage="control")
    elif request.action == "resume_analysis":
        if not actions["resume_analysis"]:
            raise HTTPException(status_code=409, detail="当前任务状态不允许继续分析")
        job_store.update_control(
            job_id,
            analysis_paused=False,
            analysis_stop_requested=False,
            stop_all_requested=False,
        )
        crawl_is_active = str(job.get("crawl_status") or "") in {"queued", "running", "pausing"}
        job_store.update(
            job_id,
            status="running" if crawl_is_active else "analysis_running",
            analysis_status="running",
        )
        job_store.log(job_id, "收到控制指令：继续处理待分析内容", stage="control")
        if not crawl_is_active or not job.get("auto_analyze", True):
            pipeline = AuditPipeline(job_id=job_id)
            background_tasks.add_task(
                ResumeJobTask(job_id, pipeline.resume_pending_analysis).run,
                request.analyze_limit or int(job.get("analyze_limit") or 0),
                int(job.get("analysis_batch_size") or 5),
            )
    elif request.action == "stop_all":
        job_store.update_control(
            job_id,
            crawl_stop_requested=True,
            analysis_paused=False,
            analysis_stop_requested=True,
            stop_all_requested=True,
        )
        job_store.update(job_id, status="stopping", crawl_status="stopping", analysis_status="stopping")
        job_store.log(job_id, "收到控制指令：停止全部", stage="control")
    elif request.action == "backfill_analysis":
        job_store.log(job_id, "收到控制指令：继续分析")
        if job.get("status") == "analysis_stopping":
            job_store.update_control(
                job_id,
                analysis_paused=False,
                analysis_stop_requested=False,
                stop_all_requested=False,
            )
            job_store.update(job_id, status="running", analysis_status="running")
            job_store.log(job_id, "已取消停止分析请求，当前分析将继续")
            return enrich_job(job_store.get(job_id))
        if job.get("status") in {"queued", "running", "crawl_pausing", "stopping", "analysis_running"}:
            raise HTTPException(status_code=409, detail="任务仍在运行或停止中，暂不能启动继续分析")
        job_store.update_control(
            job_id,
            analysis_paused=False,
            analysis_stop_requested=False,
            stop_all_requested=False,
        )
        pipeline = AuditPipeline(job_id=job_id)
        background_tasks.add_task(
            pipeline.resume_pending_analysis,
            request.analyze_limit or int(job.get("analyze_limit") or 0),
            int(job.get("analysis_batch_size") or 5),
        )
    else:
        raise HTTPException(status_code=400, detail=f"Unsupported action: {request.action}")

    return enrich_job(job_store.get(job_id))


@app.delete("/api/jobs/{job_id}")
def delete_job(
    job_id: str, principal: Principal = Depends(principal_provider)
):
    job = _require_job(job_id, principal, permission="manage")
    from contextlib import ExitStack
    from backend.task_admission.execution import execution_lock
    with ExitStack() as guards:
        if _authz_enabled():
            admission = investigation_creation_store.admission
            db = guards.enter_context(admission.connect())
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM task_admissions WHERE job_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1", (job_id,)).fetchone()
            task_id = row["task_id"] if row else "legacy:" + job_id
            if not guards.enter_context(execution_lock(admission.db_path, task_id)):
                raise HTTPException(409, detail="后台尚未停止，请稍后再删除。")
            if row and row["state"] == "RESERVED":
                raise HTTPException(409, detail="请先结束整个任务，等待后台停止后再删除。")
            if not row:
                job = job_store.get(job_id)
                stats = ingestion_store.stats_for_task(job_id)
                if job.get("status") not in {"completed", "failed"} or stats.get("analyzing_count") or stats.get("queued_analysis_count"):
                    raise HTTPException(409, detail="历史任务结束状态尚未核实，请联系管理员。")
        else:
            job_store.update_control(job_id, crawl_stop_requested=True, analysis_paused=False,
                                     analysis_stop_requested=True, stop_all_requested=True)
            if job.get("status") not in {"completed", "failed", "stopped", "interrupted"}:
                job_store.update(job_id, status="stopping")
        job_store.log(job_id, "收到控制指令：删除任务及关联分析帖子")
        job_store.archive(job_id)
        deleted_result_count = audit_result_store.delete_for_job(job_id)
        return {"ok": True, "id": job_id, "deleted_result_count": deleted_result_count}


@app.get("/api/jobs/{job_id}/items")
def get_job_items(
    job_id: str, principal: Principal = Depends(principal_provider)
):
    job = _require_job(job_id, principal)
    return {"items": job.get("items", [])}


@app.get("/api/jobs/{job_id}/audit-results")
def get_job_audit_results(
    job_id: str,
    after_id: int = 0,
    offset: int = 0,
    limit: int = 500,
    decision: str = "",
    risk_level: str = "",
    result_category: Literal["", "high", "medium", "review", "safe"] = "",
    author_key: str = "",
    keyword: str = "",
    sort: str = "id",
    compact: bool = False,
    principal: Principal = Depends(principal_provider),
):
    _require_job(job_id, principal)
    return audit_result_store.list_results(
        job_id,
        after_id=max(0, after_id),
        offset=max(0, offset),
        limit=limit,
        decision=decision,
        risk_level=risk_level,
        result_category=result_category,
        author_key=author_key,
        keyword=keyword,
        sort=sort,
        compact=compact,
    )


@app.get("/api/audit-results")
def list_audit_results(
    job_id: str = "",
    after_id: int = 0,
    offset: int = 0,
    limit: int = 500,
    decision: str = "",
    risk_level: str = "",
    result_category: Literal["", "high", "medium", "review", "safe"] = "",
    author_key: str = "",
    keyword: str = "",
    sort: str = "latest",
    compact: bool = False,
    principal: Principal = Depends(principal_provider),
    monitored_user_id: str | None = None,
    as_of: datetime | None = None,
):
    owner, grants = _job_list_scope(principal)
    if monitored_user_id is not None:
        account = job_store.get_monitored_user(monitored_user_id, owner_user_id=owner)
        if account is None:
            raise HTTPException(status_code=404, detail="Monitored user not found")
        if job_id or after_id or decision or risk_level or result_category or author_key or keyword or sort != "latest":
            raise HTTPException(status_code=422, detail="Incompatible monitored risk filters")
        if as_of is not None:
            earliest = datetime.min.replace(tzinfo=timezone.utc) + timedelta(days=365)
            if as_of.tzinfo is None or not earliest <= as_of <= datetime.now(timezone.utc):
                raise HTTPException(status_code=422, detail="Invalid monitored risk window end")
        return audit_result_store.list_monitored_risk_outputs(
            account, owner_user_id=owner, granted_job_ids=grants,
            offset=max(0, offset), limit=limit, as_of=as_of,
        )
    return audit_result_store.list_results(
        job_id,
        after_id=max(0, after_id),
        offset=max(0, offset),
        limit=limit,
        decision=decision,
        risk_level=risk_level,
        result_category=result_category,
        author_key=author_key,
        keyword=keyword,
        sort=sort,
        compact=compact,
        owner_user_id=owner,
        granted_job_ids=grants,
    )


@app.get("/api/audit-results/{result_id}")
def get_audit_result_detail(
    result_id: int, principal: Principal = Depends(principal_provider)
):
    item = _require_result(result_id, principal)
    item = _sanitize_audit_result_media(item)
    revision_id = str(item.get("audit_config_revision_id") or "")
    revision = audit_config_revision_store.get(revision_id) if revision_id else None
    job = job_store.get_summary(str(item.get("job_id") or ""), log_limit=0) if item.get("job_id") else None
    evidence_groups = build_evidence_groups(item)
    current_revision_id = str((job or {}).get("current_audit_config_revision_id") or "")
    return {
        "audit_result": item,
        "audit_config_revision": revision or {},
        "evidence_groups": evidence_groups,
        "is_historical_config": bool(revision_id and current_revision_id and revision_id != current_revision_id),
    }


@app.patch("/api/audit-results/{result_id}/review")
def review_audit_result(
    result_id: int,
    request: AuditResultReviewRequest,
    principal: Principal = Depends(principal_provider),
):
    _require_result(result_id, principal, permission="manage")
    owner, grants = _job_list_scope(principal)
    try:
        item = audit_result_store.review_result(
            result_id,
            status=request.status,
            note=request.note,
            reviewer=principal.id,
            owner_user_id=owner,
            granted_job_ids=grants,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Audit result not found")
    item = _sanitize_audit_result_media(item)
    evidence_groups = build_evidence_groups(item)
    revision_id = str(item.get("audit_config_revision_id") or "")
    revision = audit_config_revision_store.get(revision_id) if revision_id else None
    return {
        "audit_result": item,
        "audit_config_revision": revision or {},
        "evidence_groups": evidence_groups,
    }


@app.get("/api/jobs/{job_id}/assets")
def get_job_asset(
    job_id: str,
    path: str,
    principal: Principal = Depends(principal_provider),
):
    _require_job(job_id, principal)

    job_root = (settings.outputs_dir / job_id).resolve()
    target = (job_root / path).resolve()
    try:
        target.relative_to(job_root)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid asset path")
    if not target.is_file():
        raise HTTPException(status_code=404, detail="Asset not found")
    return FileResponse(target)


@app.exception_handler(AdmissionError)
async def admission_error_handler(request: Request, exc):
    from fastapi.responses import JSONResponse
    return JSONResponse(status_code=409,content={"detail":{"code":exc.code,"message":str(exc),"details":exc.details}})


@app.get("/api/me/task-quota")
def current_task_quota(principal: Principal = Depends(principal_provider)):
    return {**investigation_creation_store.admission.summary(principal.id), "enabled": _authz_enabled()}


def _signal_admission_stop(row):
    if row["job_id"]:
        job_store.update_control(
            row["job_id"], crawl_stop_requested=True, analysis_stop_requested=True,
            analysis_paused=False, stop_all_requested=True,
        )
        job_store.update(row["job_id"], status="stopping")


@app.post("/api/tasks/{task_id}/cancel")
def cancel_admitted_task(task_id: str, principal: Principal = Depends(principal_provider)):
    row = investigation_creation_store.admission.cancel(
        task_id, principal.id, on_cancel=_signal_admission_stop
    )
    return {"task_id":row["task_id"],"state":row["state"],"decision":row["decision"]}


@app.post("/api/tasks/{task_id}/retry-report")
def retry_admitted_report(task_id: str, principal: Principal = Depends(principal_provider),
                          idempotency_key: str = Header(alias="Idempotency-Key")):
    from backend.task_admission.legacy import enqueue_resume, replay_resume
    admission = investigation_creation_store.admission
    row = admission.for_task(task_id)
    if not row or row["owner_id"] != principal.id:
        raise HTTPException(404,detail="任务不存在。")
    replay = replay_resume(admission,row["job_id"],owner=principal.id,action="resume_report",key=idempotency_key)
    if replay:
        return {"task_id":replay["task_id"],"state":replay["state"]}
    if row["reason"] != "report_generation_failed":
        raise HTTPException(409,detail="该任务不处于报告生成失败状态。")
    job = _require_job(row["job_id"],principal,permission="manage")
    retried = enqueue_resume(admission,job,owner=principal.id,action="resume_report",key=idempotency_key)
    return {"task_id":retried["task_id"],"state":retried["state"]}
