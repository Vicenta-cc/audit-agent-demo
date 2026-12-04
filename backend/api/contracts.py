from __future__ import annotations

from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.investigation_creation.public_projection import (
    InvestigationConversationArtifact,
    InvestigationDraftArtifact,
    InvestigationRunArtifact,
    PublicInvestigationDraft,
    PublicInvestigationRunProjection,
)
from backend.investigation.contracts import MonitoredInvestigationTarget
from backend.investigation.public_stream import (
    PublicActivityPayload,
    PublicAnswerDeltaPayload,
    PublicAnswerResetPayload,
)
from backend.investigation_creation.scope_selection import RegionSelectionHistory


class PublicApiModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class AuditRiskSummaryResponse(PublicApiModel):
    status: Literal["risk", "review", "safe", "empty"]
    risk_count: int = Field(ge=0)
    review_count: int = Field(ge=0)
    high_count: int = Field(ge=0, default=0)
    medium_count: int = Field(ge=0, default=0)
    low_count: int = Field(ge=0, default=0)


class ReportVersionSummaryResponse(PublicApiModel):
    report_version_id: str
    report_id: str
    task_id: str
    version_number: int = Field(ge=1)
    status: Literal["published"] = "published"
    title: str
    presentation_version: str
    published_at: str


class ReportVersionListResponse(PublicApiModel):
    task_id: str
    items: tuple[ReportVersionSummaryResponse, ...] = ()
    latest_report_version_id: str | None = None


class ReportTextBlockResponse(PublicApiModel):
    text: str


class ReportKeyMetricResponse(PublicApiModel):
    label: str
    value: str
    detail: str = ""


class ReportCitationActionResponse(PublicApiModel):
    type: Literal["evidence_drawer"] = "evidence_drawer"
    label: str
    claim_ref: str


class ReportCaseBlockResponse(PublicApiModel):
    title: str
    text: str
    citation_actions: tuple[ReportCitationActionResponse, ...] = ()


class ReportSectionResponse(PublicApiModel):
    section_id: str
    title: str
    paragraphs: tuple[ReportTextBlockResponse, ...]


class PublishedReportPresentationResponse(PublicApiModel):
    presentation_version: str
    title: str
    summary: ReportTextBlockResponse
    key_metrics: tuple[ReportKeyMetricResponse, ...]
    sections: tuple[ReportSectionResponse, ...]
    case_blocks: tuple[ReportCaseBlockResponse, ...]
    conclusion: ReportTextBlockResponse
    data_quality_note: ReportTextBlockResponse


class PublishedReportDetailResponse(PublicApiModel):
    report_version_id: str
    report_id: str
    task_id: str
    version_number: int = Field(ge=1)
    status: Literal["published"] = "published"
    title: str
    published_at: str
    presentation: PublishedReportPresentationResponse


class CreateInvestigationTurnRequest(PublicApiModel):
    client_message_id: str = Field(min_length=1, max_length=200)
    content: str = Field(min_length=1, max_length=4_000)


class GenerateInvestigationConfirmationPreviewRequest(PublicApiModel):
    client_message_id: str = Field(min_length=1, max_length=200)
    draft_id: str = Field(min_length=1, max_length=160)
    expected_revision: int = Field(ge=1)


class InvestigationSessionResponse(PublicApiModel):
    session_id: str
    report_version_id: str
    status: Literal["active", "closed"]
    created_at: str
    updated_at: str


class InvestigationWorkspaceSessionResponse(PublicApiModel):
    monitored_target: MonitoredInvestigationTarget | None = None
    workspace_session_id: str
    status: Literal["active", "closed"]
    created_at: str
    updated_at: str


class UploadedAttachmentResponse(PublicApiModel):
    id: str
    filename: str
    media_type: Literal['image', 'video']
    content_type: str
    size: int = Field(gt=0)
    sha256: str
    status: Literal['ready']
    created_at: str


class InvestigationMessageResponse(PublicApiModel):
    message_id: str
    turn_id: str = ""
    role: Literal["user", "assistant"]
    content: str
    attachments: tuple[UploadedAttachmentResponse, ...] = ()
    artifact: InvestigationConversationArtifact | None = None
    sequence: int = Field(ge=1)
    created_at: str


class InvestigationTurnStatus(str, Enum):
    RUNNING = "running"
    COMPLETED = "completed"
    INTERRUPTED = "interrupted"
    ERROR = "error"


class InvestigationPublicStage(str, Enum):
    ACCEPTED = "accepted"
    PLANNING = "planning"
    PREPARING_SOURCES = "preparing_sources"
    ACQUIRING_SOURCE = "acquiring_source"
    ANSWERING = "answering"
    COMPLETED = "completed"
    INTERRUPTED = "interrupted"
    FAILED = "failed"


class InvestigationTurnAcceptedResponse(PublicApiModel):
    session_id: str
    turn_id: str
    updated_at: str
    status: Literal[InvestigationTurnStatus.RUNNING] = InvestigationTurnStatus.RUNNING


class InvestigationWorkspaceReportTurnAcceptedResponse(PublicApiModel):
    turn_id: str
    updated_at: str
    status: Literal[InvestigationTurnStatus.RUNNING] = InvestigationTurnStatus.RUNNING


class InvestigationTurnStatusResponse(PublicApiModel):
    session_id: str
    turn_id: str
    status: InvestigationTurnStatus
    stage: InvestigationPublicStage
    answer: str = ""
    safe_message: str = ""
    retryable: bool = False
    artifact: InvestigationConversationArtifact | None = None
    updated_at: str

    @model_validator(mode="after")
    def validate_terminal_payload(self) -> "InvestigationTurnStatusResponse":
        if self.status is InvestigationTurnStatus.COMPLETED and not self.answer.strip():
            raise ValueError("completed turn requires an answer")
        if self.status in {
            InvestigationTurnStatus.INTERRUPTED,
            InvestigationTurnStatus.ERROR,
        } and not self.safe_message.strip():
            raise ValueError("failed turn requires a safe message")
        return self


class InvestigationWorkspaceTurnStatusResponse(PublicApiModel):
    turn_id: str
    status: InvestigationTurnStatus
    stage: InvestigationPublicStage
    answer: str = ""
    safe_message: str = ""
    retryable: bool = False
    artifact: InvestigationConversationArtifact | None = None
    updated_at: str

    @model_validator(mode="after")
    def validate_terminal_payload(self) -> "InvestigationWorkspaceTurnStatusResponse":
        if self.status is InvestigationTurnStatus.COMPLETED and not self.answer.strip():
            raise ValueError("completed turn requires an answer")
        if self.status in {
            InvestigationTurnStatus.INTERRUPTED,
            InvestigationTurnStatus.ERROR,
        } and not self.safe_message.strip():
            raise ValueError("failed turn requires a safe message")
        return self


class InvestigationActivityEventResponse(PublicActivityPayload):
    event_id: str
    turn_id: str
    sequence: int = Field(ge=1)
    occurred_at: str


class InvestigationAnswerDraftResponse(PublicApiModel):
    message_id: str = Field(pattern=r"^public-answer:[0-9a-f]{16,64}$")
    revision: int = Field(ge=1)
    text: str = ""
    event_sequence: int = Field(ge=1)


class InvestigationRoundResponse(PublicApiModel):
    round_number: int = Field(ge=1)
    label: str
    draft_id: str
    title: str
    draft_revision: int = Field(ge=1)
    draft_status: str
    run: PublicInvestigationRunProjection | None = None


class InvestigationWorkspaceStateResponse(PublicApiModel):
    multi_round_enabled: bool = False
    rounds: tuple[InvestigationRoundResponse, ...] = ()
    resource_continuity_enabled: bool = False
    workspace: InvestigationWorkspaceSessionResponse
    messages: tuple[InvestigationMessageResponse, ...] = ()
    latest_turn: InvestigationTurnStatusResponse | None = None
    draft_artifact: InvestigationDraftArtifact | None = None
    run: PublicInvestigationRunProjection | None = None
    report_messages: tuple[InvestigationMessageResponse, ...] = ()
    latest_report_turn: InvestigationWorkspaceTurnStatusResponse | None = None
    activity_events: tuple[InvestigationActivityEventResponse, ...] = ()
    region_selection_history: tuple[RegionSelectionHistory, ...] = ()
    creation_answer_draft: InvestigationAnswerDraftResponse | None = None
    report_answer_draft: InvestigationAnswerDraftResponse | None = None


class InvestigationTurnEventResponse(PublicApiModel):
    event_id: str
    turn_id: str
    sequence: int = Field(ge=1)
    stage: InvestigationPublicStage
    occurred_at: str
    answer: str = ""
    safe_message: str = ""
    retryable: bool = False
    artifact: InvestigationConversationArtifact | None = None

    @model_validator(mode="after")
    def validate_terminal_payload(self) -> "InvestigationTurnEventResponse":
        if self.stage is InvestigationPublicStage.COMPLETED and not self.answer.strip():
            raise ValueError("completed event requires an answer")
        if self.stage in {
            InvestigationPublicStage.INTERRUPTED,
            InvestigationPublicStage.FAILED,
        } and not self.safe_message.strip():
            raise ValueError("failed event requires a safe message")
        return self


class InvestigationAnswerDeltaEventResponse(PublicAnswerDeltaPayload):
    event_id: str
    turn_id: str
    sequence: int = Field(ge=1)
    occurred_at: str


class InvestigationAnswerResetEventResponse(PublicAnswerResetPayload):
    event_id: str
    turn_id: str
    sequence: int = Field(ge=1)
    occurred_at: str
