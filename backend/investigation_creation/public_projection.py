from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field

from .contracts import (
    ConfirmationPreview,
    DraftStatus,
    InvestigationOptions,
    Platform,
    PlatformOption,
    RecallLexiconSummary,
    RuleSetRevisionSummary,
    RunStatus,
    StrictModel,
    TemporaryRuleSetProposal,
    TemporaryRuleSetJudgement,
    InvestigationDraftConfiguration,
    LegacyInvestigationDraftConfigurationV3,
    InvestigationConfiguration,
)
from .scope_intent import PublicRelevanceScopeState


class PublicDraftConfiguration(InvestigationDraftConfiguration):
    relevance_scope_state: PublicRelevanceScopeState | None = None


def public_configuration(configuration):
    payload = configuration.model_dump(mode='json') if hasattr(configuration, 'model_dump') else dict(configuration)
    investigation = payload.get('investigation')
    if isinstance(investigation, dict):
        payload['investigation'] = {key: value for key, value in investigation.items()
                                    if key != 'target_source'}
    state = payload.get('relevance_scope_state')
    if state is not None:
        # Only these display fields can cross any API/model/SSE boundary.
        payload['relevance_scope_state'] = {key: state[key]
            for key in PublicRelevanceScopeState.model_fields if key in state}
    return payload


class PublicInvestigationDraft(StrictModel):
    id: str
    status: DraftStatus
    current_revision: int = Field(ge=1)
    title: str
    objective: str
    configuration: PublicDraftConfiguration | LegacyInvestigationDraftConfigurationV3 | InvestigationConfiguration
    created_at: str
    updated_at: str
    confirmed_revision: int | None = None
    confirmed_at: str = ""


class PublicInvestigationRunProjection(StrictModel):
    run_id: str
    draft_id: str
    draft_revision: int = Field(ge=1)
    status: RunStatus
    job_id: str = ""
    crawl_status: str
    analysis_status: str
    task_stats: dict[str, Any]
    audit_results: list[dict[str, Any]] = Field(default_factory=list)
    logs: list[dict[str, Any]] = Field(default_factory=list)
    available_actions: dict[str, bool] = Field(default_factory=dict)
    recovery_blocker: str = ""
    report_status: str
    report_version_id: str = ""
    error_code: str = ""
    error_message: str = ""
    created_at: str
    updated_at: str
    started_at: str = ""
    completed_at: str = ""


class InvestigationDraftSuggestion(StrictModel):
    title: str
    objective: str
    mode: Literal["search", "creator", "detail", "upload"]
    creator_url: str = ""
    post_url: str | None = Field(default=None, exclude_if=lambda value: value is None)
    platform_options: list[PlatformOption]
    selected_platform: Platform
    search_terms: list[str] = Field(default_factory=list)
    ruleset_revision: RuleSetRevisionSummary | None = None
    temporary_ruleset: TemporaryRuleSetJudgement | None = None
    recall_lexicons: list[RecallLexiconSummary] = Field(default_factory=list)


class ProposalPresentation(StrictModel):
    # Legacy records remain readable; absent identity never permits adoption.
    presentation_id: str | None = None
    session_id: str
    source_user_turn_id: str
    source_user_message_id: str
    assistant_message_id: str
    presented_at: str
    proposal_id: str
    proposal_version: int = Field(ge=1)
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    snapshot: TemporaryRuleSetProposal
    presentation_format: Literal["ruleset-proposal-text-v1"]
    text: str
    boundary: Literal["durable_public_assistant_message"]


class RuleSetProposalPresentationArtifact(StrictModel):
    artifact_type: Literal["ruleset_proposal_presentation"] = "ruleset_proposal_presentation"
    proposal_presentations: list[ProposalPresentation] = Field(min_length=1)


class InvestigationDraftArtifact(StrictModel):
    artifact_type: Literal["investigation_draft"] = "investigation_draft"
    presentation_stage: Literal["suggestion", "confirmation"] = "suggestion"
    draft_id: str
    draft_revision: int = Field(ge=1)
    draft: PublicInvestigationDraft
    confirmation_preview: ConfirmationPreview
    suggestion: InvestigationDraftSuggestion | None = None
    proposal_presentations: list[ProposalPresentation] = Field(default_factory=list)


class InvestigationRunArtifact(StrictModel):
    artifact_type: Literal["investigation_run"] = "investigation_run"
    run_id: str
    run: PublicInvestigationRunProjection
    proposal_presentations: list[ProposalPresentation] = Field(default_factory=list)


InvestigationConversationArtifact = Annotated[
    InvestigationDraftArtifact | InvestigationRunArtifact | RuleSetProposalPresentationArtifact,
    Field(discriminator="artifact_type"),
]


def public_draft(draft: Any) -> PublicInvestigationDraft:
    return PublicInvestigationDraft(
        id=draft.id if not isinstance(draft, dict) else draft.get("id"),
        status=draft.status if not isinstance(draft, dict) else draft.get("status"),
        current_revision=(
            draft.current_revision
            if not isinstance(draft, dict)
            else draft.get("current_revision")
        ),
        title=draft.title if not isinstance(draft, dict) else draft.get("title"),
        objective=(
            draft.objective if not isinstance(draft, dict) else draft.get("objective")
        ),
        configuration=public_configuration(
            draft.configuration
            if not isinstance(draft, dict)
            else draft.get("configuration")
        ),
        created_at=(
            draft.created_at if not isinstance(draft, dict) else draft.get("created_at")
        ),
        updated_at=(
            draft.updated_at if not isinstance(draft, dict) else draft.get("updated_at")
        ),
        confirmed_revision=(
            draft.confirmed_revision
            if not isinstance(draft, dict)
            else draft.get("confirmed_revision")
        ),
        confirmed_at=(
            draft.confirmed_at
            if not isinstance(draft, dict)
            else draft.get("confirmed_at", "")
        ),
    )


def tool_draft_view(view):
    # Tool receipts retain their existing Draft shape while the new private
    # provenance stays confined to durable storage.
    payload = view.model_dump(mode='json')
    payload['draft']['configuration'] = public_configuration(view.draft.configuration)
    return payload


def public_run(run: Any) -> PublicInvestigationRunProjection:
    def value(name: str, default: Any = None) -> Any:
        if isinstance(run, dict):
            return run.get(name, default)
        return getattr(run, name, default)

    return PublicInvestigationRunProjection(
        run_id=value("run_id"),
        draft_id=value("draft_id"),
        draft_revision=value("draft_revision"),
        status=value("status"),
        job_id=value("job_id", ""),
        crawl_status=value("crawl_status"),
        analysis_status=value("analysis_status"),
        task_stats=value("task_stats", {}),
        audit_results=value("audit_results", []),
        logs=value("logs", []),
        available_actions=value("available_actions", {}),
        recovery_blocker=value("recovery_blocker", ""),
        report_status=value("report_status"),
        report_version_id=value("report_version_id", ""),
        error_code=value("error_code", ""),
        error_message=value("error_message", ""),
        created_at=value("created_at"),
        updated_at=value("updated_at"),
        started_at=value("started_at", ""),
        completed_at=value("completed_at", ""),
    )


def draft_artifact(
    view: Any,
    *,
    options: InvestigationOptions | None = None,
    recommended_lexicon_ids: set[str] | None = None,
    presentation_stage: Literal["suggestion", "confirmation"] = "suggestion",
) -> InvestigationDraftArtifact:
    draft = public_draft(view.draft)
    preview = ConfirmationPreview.model_validate(view.confirmation_preview)
    suggestion = None
    if options is not None:
        suggestion = InvestigationDraftSuggestion(
            title=draft.title,
            objective=draft.objective,
            mode=preview.mode,
            creator_url=preview.creator_url,
            post_url=preview.post_url,
            platform_options=list(options.platforms),
            selected_platform=preview.platform,
            search_terms=list(preview.resolved_search_terms),
            ruleset_revision=preview.ruleset_revision,
            temporary_ruleset=preview.temporary_ruleset,
            recall_lexicons=[
                lexicon
                for lexicon in options.recall_lexicons
                if lexicon.available
                and (
                    recommended_lexicon_ids is None
                    or lexicon.id in recommended_lexicon_ids
                )
            ],
        )
    return InvestigationDraftArtifact(
        presentation_stage=presentation_stage,
        draft_id=draft.id,
        draft_revision=draft.current_revision,
        draft=draft,
        confirmation_preview=preview,
        suggestion=suggestion,
    )


def run_artifact(run: Any) -> InvestigationRunArtifact:
    projection = public_run(run)
    return InvestigationRunArtifact(run_id=projection.run_id, run=projection)
