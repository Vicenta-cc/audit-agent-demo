from __future__ import annotations

from typing import Any, Callable
import sqlite3

from fastapi import APIRouter, Depends, Header, Query, Request, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from backend.api.contracts import (
    AuditRiskSummaryResponse,
    CreateInvestigationTurnRequest,
    GenerateInvestigationConfirmationPreviewRequest,
    InvestigationMessageResponse,
    InvestigationTurnAcceptedResponse,
    InvestigationTurnStatusResponse,
    InvestigationWorkspaceTurnStatusResponse,
    InvestigationWorkspaceStateResponse,
    InvestigationWorkspaceSessionResponse,
    InvestigationWorkspaceReportTurnAcceptedResponse,
    PublishedReportDetailResponse,
)
from backend.api.investigation import (
    _is_public_conversation_message,
    _raise_public_error,
    _turn_status_response,
    public_activity_events_for_turns,
    public_answer_draft_for_turn,
    turn_event_stream_response,
)
from backend.api.investigation_creation import (
    _raise_public_error as _raise_creation_error,
)
from backend.investigation.contracts import MonitoredInvestigationTarget
from backend.investigation_creation.errors import InvestigationCreationError
from backend.investigation_creation.principal import (
    LocalPrincipalProvider,
    Principal,
    PrincipalProvider,
)
from backend.api.reporting import published_report_detail_response
from backend.audit_agent.config import settings
from backend.audit_agent.creator_url import douyin_author_profile_url


from backend.resource_management.edit_entry import EditTarget
from backend.uploaded_media import UploadedMediaError


class CreateWorkspaceTurnRequest(CreateInvestigationTurnRequest):
    content: str = Field(default='', max_length=4_000)
    attachment_ids: list[str] = Field(default_factory=list)
    resource_edit: EditTarget | None = None

    @model_validator(mode='after')
    def require_message(self):
        if not self.content.strip() and not self.attachment_ids:
            raise ValueError('请填写消息或添加附件。')
        if any(not item.strip() for item in self.attachment_ids) or len(set(self.attachment_ids)) != len(self.attachment_ids):
            raise ValueError('附件引用必须非空且不能重复。')
        return self


class InvestigationProfileTargetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    display_name: str = Field(min_length=1, max_length=200)
    profile_url: str = Field(min_length=1, max_length=2048)

    @field_validator("profile_url")
    @classmethod
    def canonical_profile_url(cls, value: str) -> str:
        canonical = douyin_author_profile_url({"profile_url": value})
        if not canonical:
            raise ValueError("请提供有效的抖音用户主页链接。")
        return canonical


class CreateInvestigationWorkspaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_key: str = Field(default="", max_length=200)
    monitored_user_id: str | None = Field(default=None, min_length=1, max_length=200)
    profile_target: InvestigationProfileTargetRequest | None = None


class ReportSourceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    report_version_id: str = Field(min_length=1, max_length=200)
    label: str = Field(min_length=1, max_length=80, pattern=r"\S")

class RegisterReportSourcesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reports: list[ReportSourceRequest] = Field(min_length=1, max_length=20)


class InvestigationWorkspaceListItem(BaseModel):
    workspace_session_id: str
    run_id: str = ""
    title: str
    updated_at: str
    run_status: str
    presentation_stage: str
    read_error: str = ""
    risk_summary: AuditRiskSummaryResponse | None = None


class InvestigationWorkspaceListResponse(BaseModel):
    items: list[InvestigationWorkspaceListItem]
    has_more: bool


def create_investigation_conversation_router(
    service: Any,
    executor: Any,
    *,
    principal_provider: PrincipalProvider | None = None,
    report_service: Any | None = None,
    report_executor: Any | None = None,
    report_store: Any | None = None,
    bind_report_session_owner: bool = False,
    visible_monitored_user: Callable[[str, Principal], dict | None] | None = None,
) -> APIRouter:
    router = APIRouter(tags=["investigation-creation-conversation"])
    provide_principal = principal_provider or LocalPrincipalProvider()

    @router.post("/api/investigation-workspaces/{workspace_session_id}/report-sources")
    def register_report_sources(workspace_session_id: str, request: RegisterReportSourcesRequest,
                                principal: Principal = Depends(provide_principal)):
        if service.report_collection is None:
            raise HTTPException(404, detail="统一报告查询未启用。")
        try:
            sources = service.report_collection.register(workspace_session_id, principal,
                [r.model_dump() for r in request.reports])
            from backend.report_collection.service import public_source
            return {"reports": [public_source(s) for s in sources]}
        except PermissionError:
            raise HTTPException(404, detail="报告不可访问。")
        except (ValueError, sqlite3.IntegrityError):
            raise HTTPException(400, detail="报告来源或名称无效。")
        except Exception as exc:
            _raise_public_error(exc)

    @router.get("/api/investigation-workspaces/{workspace_session_id}/report-sources")
    def get_report_sources(workspace_session_id: str, principal: Principal = Depends(provide_principal)):
        if service.report_collection is None:
            raise HTTPException(404, detail="统一报告查询未启用。")
        try:
            from backend.report_collection.service import public_source
            return {"reports": [public_source(s) for s in service.report_collection.members(workspace_session_id, principal)]}
        except PermissionError:
            raise HTTPException(404, detail="报告不可访问。")
        except Exception as exc:
            _raise_public_error(exc)

    @router.get("/api/investigation-workspaces", response_model=InvestigationWorkspaceListResponse)
    def list_workspaces(
        limit: int = Query(default=50, ge=1, le=100),
        offset: int = Query(default=0, ge=0),
        principal: Principal = Depends(provide_principal),
    ) -> InvestigationWorkspaceListResponse:
        try:
            items = service.list_workspaces(principal=principal, limit=limit + 1, offset=offset)
            return InvestigationWorkspaceListResponse(items=items[:limit], has_more=len(items) > limit)
        except Exception as exc:
            _raise_public_error(exc)

    @router.post(
        "/api/investigation-workspaces",
        response_model=InvestigationWorkspaceSessionResponse,
        status_code=201,
    )
    def create_workspace(
        request: CreateInvestigationWorkspaceRequest,
        principal: Principal = Depends(provide_principal),
    ) -> InvestigationWorkspaceSessionResponse:
        try:
            if request.monitored_user_id is not None and request.profile_target is not None:
                raise HTTPException(422, detail="重点用户与主页目标不能同时指定。")
            if (request.monitored_user_id is not None or request.profile_target is not None) and request.workspace_key.strip():
                raise HTTPException(422, detail="从账号主页发起调查时请创建独立工作区。")
            target = None
            if request.monitored_user_id is not None:
                account = visible_monitored_user(request.monitored_user_id, principal) if visible_monitored_user else None
                if not account:
                    raise HTTPException(404, detail="找不到该重点用户。")
                # JobStore returns a canonical Douyin homepage derived from the stored identity.
                if account["platform"] != "dy" or not account["profile_url"]:
                    raise HTTPException(422, detail="该重点用户缺少可用于调查的抖音主页。")
                target = MonitoredInvestigationTarget(id=account["id"], display_name=account["display_name"],
                                                      profile_url=account["profile_url"])
            elif request.profile_target is not None:
                profile = request.profile_target
                target = MonitoredInvestigationTarget(id=profile.profile_url,
                    display_name=profile.display_name, profile_url=profile.profile_url)
            session = service.create_session(principal=principal, workspace_key=request.workspace_key,
                                             monitored_target=target)
            return _workspace_response(session)
        except Exception as exc:
            _raise_public_error(exc)

    @router.get(
        "/api/investigation-workspaces/{workspace_session_id}/runs/{run_id}/published-report",
        response_model=PublishedReportDetailResponse,
    )
    def get_workspace_published_report(
        workspace_session_id: str,
        run_id: str,
        principal: Principal = Depends(provide_principal),
    ) -> PublishedReportDetailResponse:
        if report_store is None:
            raise RuntimeError("published report handoff is not configured")
        try:
            run = service.authorize_report_handoff(
                workspace_session_id, run_id, principal=principal
            )
            return published_report_detail_response(
                report_store, run.report_version_id
            )
        except Exception as exc:
            _raise_public_error(exc)

    @router.get(
        "/api/investigation-workspaces/{workspace_session_id}",
        response_model=InvestigationWorkspaceSessionResponse,
    )
    def get_workspace(
        workspace_session_id: str,
        principal: Principal = Depends(provide_principal),
    ) -> InvestigationWorkspaceSessionResponse:
        try:
            return _workspace_response(
                service.get_session(workspace_session_id, principal=principal)
            )
        except Exception as exc:
            _raise_public_error(exc)

    @router.get(
        "/api/investigation-workspaces/{workspace_session_id}/state",
        response_model=InvestigationWorkspaceStateResponse,
    )
    def get_workspace_state(
        workspace_session_id: str,
        principal: Principal = Depends(provide_principal),
    ) -> InvestigationWorkspaceStateResponse:
        try:
            state = service.get_workspace_state(
                workspace_session_id, principal=principal
            )
            activity_turn_ids = [
                message.turn_id
                for message in (*state.messages, *state.report_messages)
            ]
            if state.latest_turn is not None:
                activity_turn_ids.append(state.latest_turn.id)
            if state.latest_report_turn is not None:
                activity_turn_ids.append(state.latest_report_turn.id)
            return InvestigationWorkspaceStateResponse(
                multi_round_enabled=settings.investigation_multi_round_enabled,
                rounds=state.rounds,
                region_selection_history=state.region_selection_history,
                resource_continuity_enabled=settings.continuous_resource_session_enabled,
                workspace=_workspace_response(state.session),
                messages=_public_messages(service, state.messages),
                latest_turn=(
                    _turn_status_response(service, state.latest_turn)
                    if state.latest_turn is not None
                    else None
                ),
                draft_artifact=state.draft_artifact or None,
                run=(
                    state.run.model_dump(
                        mode="json", exclude={"report_session_id"}
                    )
                    if state.run is not None
                    else None
                ),
                report_messages=_public_messages(service, state.report_messages),
                latest_report_turn=(
                    _workspace_turn_status_response(service, state.latest_report_turn)
                    if state.latest_report_turn is not None
                    else None
                ),
                activity_events=public_activity_events_for_turns(
                    service.store,
                    activity_turn_ids,
                ),
                creation_answer_draft=(
                    public_answer_draft_for_turn(
                        service.store,
                        state.latest_turn.id,
                        enabled=settings.creation_answer_stream_enabled,
                    )
                    if state.latest_turn is not None
                    and state.latest_turn.status == "running"
                    else None
                ),
                report_answer_draft=(
                    public_answer_draft_for_turn(
                        service.store,
                        state.latest_report_turn.id,
                    )
                    if state.latest_report_turn is not None
                    and state.latest_report_turn.status == "running"
                    else None
                ),
            )
        except Exception as exc:
            _raise_public_error(exc)

    @router.get(
        "/api/investigation-workspaces/{workspace_session_id}/messages",
        response_model=tuple[InvestigationMessageResponse, ...],
    )
    def list_messages(
        workspace_session_id: str,
        principal: Principal = Depends(provide_principal),
    ) -> tuple[InvestigationMessageResponse, ...]:
        try:
            messages = service.get_messages(
                workspace_session_id,
                principal=principal,
                include_tool_messages=False,
            )
            return _public_messages(service, messages)
        except Exception as exc:
            _raise_public_error(exc)

    @router.post(
        "/api/investigation-workspaces/{workspace_session_id}/turns",
        response_model=InvestigationTurnAcceptedResponse,
        status_code=202,
    )
    def create_turn(
        workspace_session_id: str,
        request: CreateWorkspaceTurnRequest,
        principal: Principal = Depends(provide_principal),
    ) -> InvestigationTurnAcceptedResponse:
        try:
            turn = executor.accept_turn(
                workspace_session_id,
                client_message_id=request.client_message_id,
                content=request.content,
                principal=principal,
                **({'resource_edit': request.resource_edit.model_dump()} if request.resource_edit else {}),
                **({'attachment_ids': request.attachment_ids} if request.attachment_ids else {}),
            )
            return InvestigationTurnAcceptedResponse(
                session_id=turn.session_id,
                turn_id=turn.id,
                updated_at=turn.created_at,
            )
        except UploadedMediaError as exc:
            raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)}) from exc
        except Exception as exc:
            _raise_public_error(exc)

    @router.post(
        "/api/investigation-workspaces/{workspace_session_id}/confirmation-preview",
        response_model=InvestigationTurnStatusResponse,
    )
    def generate_confirmation_preview(
        workspace_session_id: str,
        request: GenerateInvestigationConfirmationPreviewRequest,
        principal: Principal = Depends(provide_principal),
    ) -> InvestigationTurnStatusResponse:
        try:
            turn = service.generate_confirmation_preview(
                workspace_session_id,
                client_message_id=request.client_message_id,
                draft_id=request.draft_id,
                expected_revision=request.expected_revision,
                principal=principal,
            )
            return _turn_status_response(service, turn)
        except InvestigationCreationError as exc:
            _raise_creation_error(exc)
        except Exception as exc:
            _raise_public_error(exc)

    @router.post(
        "/api/investigation-workspaces/{workspace_session_id}/runs/{run_id}/report-turns",
        response_model=InvestigationWorkspaceReportTurnAcceptedResponse,
        status_code=202,
    )
    def create_report_turn(
        workspace_session_id: str,
        run_id: str,
        request: CreateInvestigationTurnRequest,
        principal: Principal = Depends(provide_principal),
    ) -> InvestigationWorkspaceReportTurnAcceptedResponse:
        if report_service is None or report_executor is None:
            raise RuntimeError("report conversation handoff is not configured")
        try:
            run = service.authorize_report_handoff(
                workspace_session_id, run_id, principal=principal
            )
            session_arguments = {
                "anchor_key": f"m3-run:{run.run_id}",
            }
            if bind_report_session_owner:
                session_arguments["owner_principal"] = principal.id
            report_session = report_service.create_session(
                run.report_version_id,
                **session_arguments,
            )
            turn = report_executor.accept_turn(
                report_session.id,
                client_message_id=request.client_message_id,
                content=request.content,
            )
            return InvestigationWorkspaceReportTurnAcceptedResponse(
                turn_id=turn.id,
                updated_at=turn.created_at,
            )
        except Exception as exc:
            _raise_public_error(exc)

    @router.get(
        "/api/investigation-workspaces/{workspace_session_id}/runs/{run_id}/report-turns/{turn_id}",
        response_model=InvestigationWorkspaceTurnStatusResponse,
    )
    def get_report_turn(
        workspace_session_id: str,
        run_id: str,
        turn_id: str,
        principal: Principal = Depends(provide_principal),
    ) -> InvestigationWorkspaceTurnStatusResponse:
        if report_service is None:
            raise RuntimeError("report conversation handoff is not configured")
        try:
            turn = service.authorize_report_turn(
                workspace_session_id, run_id, turn_id, principal=principal
            )
            return _workspace_turn_status_response(report_service, turn)
        except Exception as exc:
            _raise_public_error(exc)

    @router.get(
        "/api/investigation-workspaces/{workspace_session_id}/runs/{run_id}/report-turns/{turn_id}/events"
    )
    async def stream_report_turn_events(
        workspace_session_id: str,
        run_id: str,
        turn_id: str,
        request: Request,
        after_sequence: int = Query(default=0, ge=0),
        last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
        principal: Principal = Depends(provide_principal),
    ) -> StreamingResponse:
        if report_service is None:
            raise RuntimeError("report conversation handoff is not configured")
        try:
            service.authorize_report_turn(
                workspace_session_id, run_id, turn_id, principal=principal
            )
            return turn_event_stream_response(
                report_service,
                turn_id,
                request,
                after_sequence=after_sequence,
                last_event_id=last_event_id,
            )
        except Exception as exc:
            _raise_public_error(exc)

    @router.post(
        "/api/investigation-workspaces/{workspace_session_id}/runs/{run_id}/report-turns/{turn_id}/resume",
        response_model=InvestigationWorkspaceReportTurnAcceptedResponse,
        status_code=202,
    )
    def resume_report_turn(
        workspace_session_id: str,
        run_id: str,
        turn_id: str,
        principal: Principal = Depends(provide_principal),
    ) -> InvestigationWorkspaceReportTurnAcceptedResponse:
        if report_executor is None:
            raise RuntimeError("report conversation handoff is not configured")
        try:
            service.authorize_report_turn(
                workspace_session_id, run_id, turn_id, principal=principal
            )
            turn = report_executor.resume_turn(turn_id)
            return InvestigationWorkspaceReportTurnAcceptedResponse(
                turn_id=turn.id,
                updated_at=turn.created_at,
            )
        except Exception as exc:
            _raise_public_error(exc)

    @router.get(
        "/api/investigation-workspace-turns/{turn_id}",
        response_model=InvestigationTurnStatusResponse,
    )
    def get_turn(
        turn_id: str,
        principal: Principal = Depends(provide_principal),
    ) -> InvestigationTurnStatusResponse:
        try:
            return _turn_status_response(
                service, service.authorize_turn(turn_id, principal=principal)
            )
        except Exception as exc:
            _raise_public_error(exc)

    @router.get("/api/investigation-workspace-turns/{turn_id}/events")
    async def stream_turn_events(
        turn_id: str,
        request: Request,
        after_sequence: int = Query(default=0, ge=0),
        last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
        principal: Principal = Depends(provide_principal),
    ) -> StreamingResponse:
        try:
            service.authorize_turn(turn_id, principal=principal)
            return turn_event_stream_response(
                service,
                turn_id,
                request,
                after_sequence=after_sequence,
                last_event_id=last_event_id,
            )
        except Exception as exc:
            _raise_public_error(exc)

    @router.post(
        "/api/investigation-workspace-turns/{turn_id}/resume",
        response_model=InvestigationTurnAcceptedResponse,
        status_code=202,
    )
    def resume_turn(
        turn_id: str,
        principal: Principal = Depends(provide_principal),
    ) -> InvestigationTurnAcceptedResponse:
        try:
            service.authorize_turn(turn_id, principal=principal)
            turn = executor.resume_turn(turn_id)
            return InvestigationTurnAcceptedResponse(
                session_id=turn.session_id,
                turn_id=turn.id,
                updated_at=turn.created_at,
            )
        except Exception as exc:
            _raise_public_error(exc)

    return router


def _workspace_response(session: Any) -> InvestigationWorkspaceSessionResponse:
    return InvestigationWorkspaceSessionResponse(
        workspace_session_id=session.id,
        monitored_target=session.monitored_target,
        status=session.status,
        created_at=session.created_at,
        updated_at=session.updated_at,
    )


def _public_messages(
    service: Any, messages: Any
) -> tuple[InvestigationMessageResponse, ...]:
    output = []
    for message in messages:
        if not _is_public_conversation_message(service, message):
            continue
        artifact = None
        if message.role == "assistant" and message.turn_id:
            artifact = service.store.get_turn(message.turn_id).public_artifact or None
        output.append(
            InvestigationMessageResponse(
                message_id=message.id,
                turn_id=message.turn_id,
                role=message.role,
                content=message.content,
                attachments=tuple(message.metadata.get('attachments') or ()),
                artifact=artifact,
                sequence=message.sequence,
                created_at=message.created_at,
            )
        )
    return tuple(output)


def _workspace_turn_status_response(
    service: Any, turn: Any
) -> InvestigationWorkspaceTurnStatusResponse:
    status = _turn_status_response(service, turn)
    return InvestigationWorkspaceTurnStatusResponse.model_validate(
        status.model_dump(mode="json", exclude={"session_id"})
    )
