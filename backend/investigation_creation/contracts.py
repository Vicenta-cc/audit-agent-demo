from __future__ import annotations

from enum import Enum
from datetime import datetime
import hashlib
import json
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
    model_serializer,
)

from backend.audit_agent.creator_url import validate_creator_url, validate_post_url
from backend.audit_agent.limits import MAX_SUPPORTED_INVESTIGATION_POSTS
from backend.resource_management.contracts import LexiconContent
from backend.rulesets.contracts import ApplicationStage, RiskLevel, RuleSetContent
from .scope_intent import RelevanceScope, RelevanceScopeState, PublicRelevanceScopeState
from .post_target import PostTargetSource


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TemporaryRuleSetProposal(StrictModel):
    proposal_id: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    version: StrictInt = Field(ge=1)
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    content: RuleSetContent
    created_at: datetime
    updated_at: datetime


class DraftStatus(str, Enum):
    DRAFT = "DRAFT"
    QUEUED = "QUEUED"


class RunStatus(str, Enum):
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    AUDIT_COMPLETED = "AUDIT_COMPLETED"
    REPORT_GENERATING = "REPORT_GENERATING"
    PUBLISHED = "PUBLISHED"
    FAILED = "FAILED"
    INTERRUPTED = "INTERRUPTED"


class Platform(str, Enum):
    XHS = "xhs"
    DOUYIN = "dy"
    KUAISHOU = "ks"
    WEIBO = "wb"
    LOCAL = "local"


class CrawlMode(str, Enum):
    SEARCH = "search"
    CREATOR = "creator"
    DETAIL = "detail"
    UPLOAD = "upload"


class KeywordSource(str, Enum):
    KEYWORD = "keyword"
    LEXICON = "lexicon"


class ScoringTemplate(str, Enum):
    BALANCED = "balanced"
    STRICT = "strict"
    OCR_FIRST = "ocr_first"
    VISION_FIRST = "vision_first"


class AnalysisCapability(str, Enum):
    TEXT = "text"
    OCR = "ocr"
    ASR = "asr"
    VISION = "vision"
    COMMENT = "comment"


InvestigationBlockerCode = Literal[
    "NO_PUBLISHED_AUDIT_POLICY",
    "NO_PUBLISHED_RULESET",
    "NO_PUBLISHED_RECALL_LEXICON",
    "INVALID_RESOURCE_REFERENCE",
    "INVALID_SOURCE_LEXICON_REFERENCE",
    "INVALID_RULESET_REFERENCE",
    "RESOURCE_STALE",
    "NO_SEARCH_TERMS",
    "PLATFORM_MISMATCH",
    "INVALID_CREATOR_URL",
    "INVALID_POST_URL",
    "NO_CRAWLER_ACCOUNT",
    "collection_service_unavailable",
    "CRAWLER_ACCOUNT_NOT_FOUND",
    "CRAWLER_ACCOUNT_PLATFORM_MISMATCH",
    "CRAWLER_ACCOUNT_DISABLED",
    "CRAWLER_ACCOUNT_LOGIN_REQUIRED",
    "CONFIRMATION_REQUIRED",
    "IDEMPOTENCY_CONFLICT",
    "TEMPORARY_RULESET_EXECUTION_UNAVAILABLE",
    "RELEVANCE_SCOPE_PENDING",
    "RELEVANCE_SCOPE_EXECUTION_UNAVAILABLE",
    "RELEVANCE_SCOPE_MODE_UNSUPPORTED",
]


class ExistingLexiconRecallPlan(StrictModel):
    strategy: Literal["existing_lexicon"]
    lexicon_id: StrictStr = Field(min_length=1, max_length=160)
    expected_runtime_content_hash: StrictStr = Field(
        pattern=r"^[0-9a-f]{64}$"
    )
    enabled_main_terms: list[StrictStr] = Field(default_factory=list, max_length=100)

    @field_validator("lexicon_id", "expected_runtime_content_hash", mode="before")
    @classmethod
    def strip_text(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @field_validator("enabled_main_terms", mode="before")
    @classmethod
    def normalize_enabled_main_terms(cls, values: object) -> object:
        return TemporaryTermsRecallPlan.normalize_terms(values)


class TemporaryTermsRecallPlan(StrictModel):
    source_edit_ref: StrictStr | None = Field(default=None, pattern=r"^resource-ref:[0-9a-f]{32}$",
                                              exclude_if=lambda value: value is None)
    strategy: Literal["temporary_terms"]
    terms: list[StrictStr] = Field(default_factory=list, max_length=100)
    source_lexicon_ids: list[StrictStr] = Field(default_factory=list, max_length=20)
    lexicon_content: LexiconContent | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )

    @field_validator("source_lexicon_ids")
    @classmethod
    def reject_session_edit_references(cls, values: list[str]) -> list[str]:
        if any(value.startswith("lexicon-edit:") for value in values):
            raise ValueError("source_lexicon_ids accepts formal lexicon IDs only, never lexicon-edit IDs; use the edit's returned recall_plan (new temporary lexicons use [])")
        return values

    @field_validator("terms")
    @classmethod
    def reject_transport_separator(cls, values: list[str]) -> list[str]:
        # MediaCrawler splits the frozen keyword string on ASCII commas.
        if any("," in value for value in values):
            raise ValueError("temporary search terms must not contain an English comma")
        return values

    @field_validator("terms", "source_lexicon_ids", mode="before")
    @classmethod
    def normalize_terms(cls, values: object) -> object:
        if not isinstance(values, (list, tuple)):
            return values
        seen: set[str] = set()
        normalized: list[object] = []
        for value in values:
            if not isinstance(value, str):
                normalized.append(value)
                continue
            text = value.strip()
            if text and text not in seen:
                seen.add(text)
                normalized.append(text)
        return normalized

    @model_validator(mode="after")
    def structured_lexicon_matches_search_terms(self) -> "TemporaryTermsRecallPlan":
        if self.lexicon_content is None:
            return self
        projected = self.lexicon_content.search_terms()
        if not projected:
            raise ValueError("structured temporary lexicon must project at least one search term")
        if projected != list(self.terms):
            raise ValueError(
                "temporary terms must exactly match the structured lexicon search projection"
            )
        return self


RecallPlan = Annotated[
    ExistingLexiconRecallPlan | TemporaryTermsRecallPlan,
    Field(discriminator="strategy"),
]


class SearchInvestigationMode(StrictModel):
    mode: Literal["search"]
    recall_plan: RecallPlan


class CreatorInvestigationMode(StrictModel):
    mode: Literal["creator"]
    creator_url: StrictStr = Field(max_length=2_000)

    @field_validator("creator_url", mode="before")
    @classmethod
    def strip_creator_url(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class DetailInvestigationMode(StrictModel):
    mode: Literal["detail"]
    post_url: StrictStr = Field(min_length=1, max_length=4_000)
    target_source: PostTargetSource | None = Field(default=None, exclude_if=lambda value: value is None)

    @field_validator("post_url", mode="before")
    @classmethod
    def strip_post_url(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class UploadedMediaAsset(StrictModel):
    id: StrictStr = Field(pattern=r"^attachment:[0-9a-f]{32}$")
    filename: StrictStr = Field(min_length=1, max_length=255)
    media_type: Literal["image", "video"]
    content_type: Literal["image/jpeg", "image/png", "image/webp", "video/mp4", "video/quicktime"]
    size: StrictInt = Field(gt=0)
    sha256: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def validate_media_type(self):
        if not self.content_type.startswith(self.media_type + "/"):
            raise ValueError("attachment media type differs from content type")
        return self


class UploadManifest(StrictModel):
    session_id: StrictStr = Field(min_length=1)
    assets: list[UploadedMediaAsset] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_identity(self):
        if len({asset.id for asset in self.assets}) != len(self.assets):
            raise ValueError("attachment identities must be unique")
        return self


class UploadInvestigationMode(StrictModel):
    mode: Literal["upload"]
    upload_manifest: UploadManifest


InvestigationMode = Annotated[
    SearchInvestigationMode | CreatorInvestigationMode | DetailInvestigationMode | UploadInvestigationMode,
    Field(discriminator="mode"),
]


class AuditPolicySelection(StrictModel):
    id: StrictStr = Field(min_length=1, max_length=160)
    expected_published_version: StrictStr = Field(min_length=1, max_length=80)
    expected_published_config_hash: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    expected_ruleset_revision_id: StrictStr = Field(min_length=1, max_length=240)
    expected_ruleset_version: StrictInt = Field(ge=1)
    expected_ruleset_content_hash: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator(
        "id",
        "expected_published_version",
        "expected_published_config_hash",
        "expected_ruleset_revision_id",
        "expected_ruleset_content_hash",
        mode="before",
    )
    @classmethod
    def strip_text(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class LegacyInvestigationDraftConfigurationV3(StrictModel):
    schema_version: Literal["investigation-draft-config-v3"] = (
        "investigation-draft-config-v3"
    )
    platform: Platform
    investigation: Annotated[
        SearchInvestigationMode | CreatorInvestigationMode, Field(discriminator="mode")
    ]
    audit_policy: AuditPolicySelection | None = None

    @model_validator(mode="before")
    @classmethod
    def discard_legacy_crawler_account(cls, value: object) -> object:
        if isinstance(value, dict) and "crawler_account_id" in value:
            return {
                key: item
                for key, item in value.items()
                if key != "crawler_account_id"
            }
        return value


class ExistingRuleSetJudgement(StrictModel):
    strategy: Literal["existing_ruleset"] = "existing_ruleset"
    ruleset_revision_id: StrictStr = Field(min_length=1, max_length=240)
    expected_ruleset_version: StrictInt = Field(ge=1)
    expected_ruleset_content_hash: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator(
        "ruleset_revision_id",
        "expected_ruleset_content_hash",
        mode="before",
    )
    @classmethod
    def strip_text(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class TemporaryRuleSetJudgement(StrictModel):
    strategy: Literal["temporary_ruleset"]
    proposal_id: StrictStr = Field(min_length=1, max_length=160)
    proposal_version: StrictInt = Field(ge=1)
    content_hash: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    content: RuleSetContent

    @model_validator(mode="after")
    def validate_hash(self) -> "TemporaryRuleSetJudgement":
        from backend.rulesets.compiler import content_hash

        if content_hash(self.content) != self.content_hash:
            raise ValueError("temporary RuleSet content hash mismatch")
        return self


RuleSetJudgement = Annotated[
    ExistingRuleSetJudgement | TemporaryRuleSetJudgement, Field(discriminator="strategy")
]


class InvestigationTaskParameters(StrictModel):
    crawler_account_id: StrictStr | None = None
    search_sort: Literal["general", "most_liked", "latest"] = "general"
    start_page: StrictInt = Field(default=1, ge=1)
    max_notes: StrictInt = Field(
        default=1, ge=1, le=MAX_SUPPORTED_INVESTIGATION_POSTS
    )
    max_total_notes: StrictInt = Field(
        default=10, ge=1, le=MAX_SUPPORTED_INVESTIGATION_POSTS
    )
    max_comments: StrictInt = Field(default=1, ge=0, le=1000)
    collect_comments: StrictBool = True
    get_sub_comment: StrictBool = False
    collect_media: StrictBool = True
    max_items_per_minute: StrictInt = Field(default=1, ge=1, le=5)
    max_concurrency: StrictInt = Field(default=1, ge=1, le=3)
    auto_analyze: StrictBool = True
    analyze_limit: StrictInt = Field(default=5, ge=0, le=10000)
    analysis_batch_size: StrictInt = Field(default=1, ge=1, le=20)

    @model_serializer(mode="wrap")
    def serialize_parameters(self, handler):
        payload = handler(self)
        if self.crawler_account_id is None:
            payload.pop("crawler_account_id", None)
        return payload


class InvestigationDraftConfiguration(StrictModel):
    schema_version: Literal["investigation-draft-config-v4"] = (
        "investigation-draft-config-v4"
    )
    platform: Platform
    investigation: InvestigationMode
    judgement: RuleSetJudgement
    task_parameters: InvestigationTaskParameters | None = None
    relevance_scope: RelevanceScope | None = None
    relevance_scope_state: RelevanceScopeState | None = None

    @model_validator(mode="after")
    def validate_upload_source(self):
        upload = self.investigation.mode == "upload"
        if upload != (self.platform == Platform.LOCAL):
            raise ValueError("uploaded sources require platform=local; local requires uploaded sources")
        if upload and (self.relevance_scope is not None or self.relevance_scope_state is not None):
            raise ValueError("uploaded sources do not support geographic collection filtering")
        return self

    @model_serializer(mode="wrap")
    def serialize_configuration(self, handler):
        payload = handler(self)
        if self.task_parameters is None:
            payload.pop("task_parameters", None)
        for key in ('relevance_scope', 'relevance_scope_state'):
            if getattr(self, key) is None:
                payload.pop(key, None)
        return payload

    @model_validator(mode='before')
    @classmethod
    def reject_null_geography(cls, value):
        if isinstance(value, dict) and any(key in value and value[key] is None
                for key in ('relevance_scope', 'relevance_scope_state')):
            raise ValueError('omit absent geography; changes require the conversation configure tool')
        return value

    @field_validator("judgement", mode="before")
    @classmethod
    def preserve_existing_default(cls, value: object) -> object:
        if isinstance(value, dict) and "strategy" not in value:
            return {"strategy": "existing_ruleset", **value}
        return value

    @model_validator(mode="before")
    @classmethod
    def discard_legacy_crawler_account(cls, value: object) -> object:
        if isinstance(value, dict) and "crawler_account_id" in value:
            return {
                key: item
                for key, item in value.items()
                if key != "crawler_account_id"
            }
        return value

class CollectionConfiguration(StrictModel):
    upload_manifest: UploadManifest | None = Field(default=None, exclude_if=lambda value: value is None)
    crawl_mode: CrawlMode = CrawlMode.SEARCH
    keyword_source: KeywordSource = KeywordSource.KEYWORD
    search_sort: Literal["general", "most_liked", "latest"] = "general"
    keywords: list[StrictStr] = Field(default_factory=list)
    post_url: StrictStr | None = None
    creator_url: StrictStr = ""
    display_name: StrictStr = ""
    start_page: StrictInt = Field(default=1, ge=1)
    max_notes: StrictInt = Field(
        default=5, ge=1
    )
    max_total_notes: StrictInt = Field(
        default=5, ge=1
    )
    max_comments: StrictInt = Field(default=300, ge=0, le=1000)
    max_concurrency: StrictInt = Field(default=1, ge=1, le=3)
    max_items_per_minute: StrictInt = Field(default=5, ge=1, le=5)
    crawler_account_id: StrictStr | None = None
    get_sub_comment: StrictBool = False
    collect_comments: StrictBool = True
    collect_media: StrictBool = True
    run_crawler: StrictBool = True
    source_output_id: StrictStr | None = None

    @model_serializer(mode="wrap")
    def serialize_collection(self, handler):
        payload = handler(self)
        if self.crawl_mode != CrawlMode.DETAIL:
            payload.pop("post_url", None)
        return payload

    @field_validator(
        "creator_url",
        "display_name",
        "crawler_account_id",
        "source_output_id",
    )
    @classmethod
    def strip_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip()

    @field_validator("keywords")
    @classmethod
    def normalize_keywords(cls, values: list[str]) -> list[str]:
        cleaned = [value.strip() for value in values]
        if any(not value for value in cleaned):
            raise ValueError("keywords must not contain blank values")
        if len(cleaned) != len(set(cleaned)):
            raise ValueError("keywords must not contain duplicates")
        return cleaned

    @model_validator(mode="after")
    def validate_mode(self) -> "CollectionConfiguration":
        if self.crawl_mode == CrawlMode.UPLOAD:
            if self.upload_manifest is None or self.run_crawler or self.source_output_id is not None:
                raise ValueError("upload collection requires a manifest without crawler or output reuse")
            if (self.keywords or self.creator_url or self.post_url is not None or self.crawler_account_id
                    or self.collect_comments or self.get_sub_comment or self.max_comments
                    or not self.collect_media or self.keyword_source != KeywordSource.KEYWORD):
                raise ValueError("upload collection cannot contain platform collection inputs")
            if self.max_notes != len(self.upload_manifest.assets) or self.max_total_notes != self.max_notes:
                raise ValueError("upload collection count must match all manifest assets")
            return self
        if self.upload_manifest is not None:
            raise ValueError("upload manifest is only allowed in upload mode")
        if max(self.max_notes, self.max_total_notes) > MAX_SUPPORTED_INVESTIGATION_POSTS:
            raise ValueError("platform collection count exceeds the supported limit")
        if not self.run_crawler and not self.source_output_id:
            raise ValueError(
                "source_output_id is required when run_crawler is false"
            )
        if self.crawl_mode == CrawlMode.DETAIL:
            if not self.post_url or validate_post_url("dy", self.post_url) != self.post_url:
                raise ValueError("detail mode requires a canonical post_url")
            if self.keywords or self.creator_url or self.keyword_source != KeywordSource.KEYWORD:
                raise ValueError("detail mode cannot contain keywords, a lexicon or a creator URL")
            if self.max_notes != 1 or self.max_total_notes != 1:
                raise ValueError("detail mode requires max_notes=max_total_notes=1")
            return self
        if self.post_url is not None:
            raise ValueError("post_url is only allowed in detail mode")
        if self.crawl_mode == CrawlMode.SEARCH:
            if self.creator_url:
                raise ValueError("creator_url is not allowed in search mode")
            if self.keyword_source == KeywordSource.KEYWORD and not self.keywords:
                raise ValueError("search keywords are required")
            if self.keyword_source == KeywordSource.LEXICON and self.keywords:
                raise ValueError(
                    "keywords must be empty when keyword_source is lexicon"
                )
        else:
            if not self.creator_url:
                raise ValueError("creator_url is required in creator mode")
            if self.keywords:
                raise ValueError("keywords are not allowed in creator mode")
            if self.keyword_source != KeywordSource.KEYWORD:
                raise ValueError("creator mode requires keyword_source=keyword")
        return self


class AnalysisConfiguration(StrictModel):
    policy_id: StrictStr = ""
    library_ids: list[StrictStr] = Field(default_factory=lambda: ["soft"])
    capabilities: list[AnalysisCapability] = Field(default_factory=list)
    scoring_template: ScoringTemplate = ScoringTemplate.BALANCED
    analyze_limit: StrictInt = Field(default=10_000, ge=0)
    analysis_batch_size: StrictInt = Field(default=5, ge=1, le=20)

    @field_validator("policy_id")
    @classmethod
    def strip_policy_id(cls, value: str) -> str:
        return value.strip()

    @field_validator("library_ids")
    @classmethod
    def normalize_string_list(cls, values: list[str]) -> list[str]:
        cleaned = [value.strip() for value in values]
        if any(not value for value in cleaned):
            raise ValueError("configuration lists must not contain blank values")
        if len(cleaned) != len(set(cleaned)):
            raise ValueError("configuration lists must not contain duplicates")
        return cleaned

    @field_validator("capabilities")
    @classmethod
    def require_unique_capabilities(
        cls, values: list[AnalysisCapability]
    ) -> list[AnalysisCapability]:
        if len(values) != len(set(values)):
            raise ValueError("capabilities must not contain duplicates")
        return values


class InvestigationConfiguration(StrictModel):
    platform: Platform
    collection: CollectionConfiguration
    analysis: AnalysisConfiguration = Field(default_factory=AnalysisConfiguration)

    @model_validator(mode="after")
    def validate_creator_scope(self) -> "InvestigationConfiguration":
        if (self.collection.crawl_mode == CrawlMode.UPLOAD) != (self.platform == Platform.LOCAL):
            raise ValueError("upload collection requires platform=local")
        if self.collection.crawl_mode == CrawlMode.DETAIL and self.platform != Platform.DOUYIN:
            raise ValueError("detail mode requires platform=dy")
        if self.collection.crawl_mode == CrawlMode.CREATOR:
            validate_creator_url(self.platform.value, self.collection.creator_url)
        return self


DraftConfiguration = (
    InvestigationDraftConfiguration
    | LegacyInvestigationDraftConfigurationV3
    | InvestigationConfiguration
)


def parse_draft_configuration(value: object) -> DraftConfiguration:
    if isinstance(
        value,
        (
            InvestigationDraftConfiguration,
            LegacyInvestigationDraftConfigurationV3,
            InvestigationConfiguration,
        ),
    ):
        return value
    if isinstance(value, dict) and value.get("schema_version") == "investigation-draft-config-v3":
        legacy = LegacyInvestigationDraftConfigurationV3.model_validate(value)
        if legacy.audit_policy is None:
            return legacy
        selection = legacy.audit_policy
        return InvestigationDraftConfiguration(
            platform=legacy.platform,
            investigation=legacy.investigation,
            judgement=ExistingRuleSetJudgement(
                ruleset_revision_id=selection.expected_ruleset_revision_id,
                expected_ruleset_version=selection.expected_ruleset_version,
                expected_ruleset_content_hash=selection.expected_ruleset_content_hash,
            ),
        )
    if isinstance(value, dict) and value.get("schema_version") == "investigation-draft-config-v4":
        return InvestigationDraftConfiguration.model_validate(value)
    return InvestigationConfiguration.model_validate(value)


class InvestigationBlocker(StrictModel):
    code: InvestigationBlockerCode
    message: StrictStr
    resource_type: StrictStr = ""
    resource_id: StrictStr = ""
    latest_safe_summary: dict[str, Any] = Field(default_factory=dict)
    management_url: StrictStr = ""


class PlatformOption(StrictModel):
    id: Platform
    name: StrictStr
    available: StrictBool = True


class RuleSetRevisionSummary(StrictModel):
    id: StrictStr
    ruleset_id: StrictStr
    name: StrictStr
    domain: StrictStr
    version: StrictInt = Field(ge=1)
    content_hash: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    enabled_rule_count: StrictInt = Field(ge=0)
    available: StrictBool = True


class RuleSetExemptionDetail(StrictModel):
    exemption_id: StrictStr
    name: StrictStr
    condition: StrictStr


class RuleSetRuleDetail(StrictModel):
    rule_id: StrictStr
    name: StrictStr
    hit_condition: StrictStr
    suggested_risk_level: RiskLevel
    rule_exemptions: list[RuleSetExemptionDetail] = Field(default_factory=list)
    application_stages: list[ApplicationStage]
    adjudication_notes: StrictStr
    enabled: StrictBool
    order: StrictInt = Field(ge=0)


class RuleSetCategoryDetail(StrictModel):
    category_id: StrictStr
    name: StrictStr
    description: StrictStr = ""
    order: StrictInt = Field(ge=0)
    rules: list[RuleSetRuleDetail]


class RuleSetRevisionDetail(StrictModel):
    id: StrictStr
    ruleset_id: StrictStr
    name: StrictStr
    domain: StrictStr
    version: StrictInt = Field(ge=1)
    content_hash: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    audit_goal: StrictStr
    general_exemptions: list[RuleSetExemptionDetail] = Field(default_factory=list)
    categories: list[RuleSetCategoryDetail]


class AuditPolicySummary(StrictModel):
    id: StrictStr
    name: StrictStr
    description: StrictStr = ""
    published_version: StrictStr
    published_config_hash: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    ruleset_revision_id: StrictStr
    ruleset_version: StrictInt = Field(ge=1)
    ruleset_content_hash: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    domain: StrictStr
    available: StrictBool = True


class RecallLexiconSummary(StrictModel):
    id: StrictStr
    title: StrictStr = ""
    risk_label: StrictStr = ""
    enabled_main_term_count: StrictInt = Field(ge=0)
    runtime_content_hash: StrictStr = ""
    enabled_main_terms: list[StrictStr] = Field(default_factory=list)
    enabled_main_terms_returned: StrictInt = Field(default=0, ge=0)
    terms_included: StrictBool = False
    terms_truncated: StrictBool = False
    available: StrictBool = True


class AuthoritativeDraftResolution(StrictModel):
    """Server-resolved resource truth for one effective Draft configuration."""

    normalized_configuration: InvestigationDraftConfiguration
    ruleset_revision: RuleSetRevisionSummary | None
    recall_lexicon: RecallLexiconSummary | None = None
    source_lexicons: list[RecallLexiconSummary] = Field(default_factory=list)
    editable_blockers: list[InvestigationBlocker] = Field(default_factory=list)


class QueryInvestigationOptions(StrictModel):
    domain_hint: StrictStr = Field(default="", max_length=200)
    mode: Literal["search", "creator", "detail", "upload"] = "search"
    platform: Platform | None = None
    ruleset_revision_ids: list[StrictStr] = Field(default_factory=list, max_length=20)
    lexicon_ids: list[StrictStr] = Field(default_factory=list, max_length=20)
    include_lexicon_terms_for_ids: list[StrictStr] = Field(
        default_factory=list, max_length=10
    )
    include_ruleset_details_for_revision_ids: list[StrictStr] = Field(
        default_factory=list, max_length=10
    )
    page_size: StrictInt = Field(default=20, ge=1, le=50)
    lexicon_term_limit: StrictInt = Field(default=50, ge=1, le=100)
    cursor: StrictStr = Field(default="", max_length=40)

    @field_validator(
        "ruleset_revision_ids",
        "lexicon_ids",
        "include_lexicon_terms_for_ids",
        "include_ruleset_details_for_revision_ids",
        mode="before",
    )
    @classmethod
    def normalize_ids(cls, values: object) -> object:
        if not isinstance(values, (list, tuple)):
            return values
        seen: set[str] = set()
        normalized: list[object] = []
        for value in values:
            if not isinstance(value, str):
                normalized.append(value)
                continue
            text = value.strip()
            if text and text not in seen:
                seen.add(text)
                normalized.append(text)
        return normalized

    @field_validator("domain_hint", "cursor", mode="before")
    @classmethod
    def strip_text(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class InvestigationOptions(StrictModel):
    platforms: list[PlatformOption]
    ruleset_revisions: list[RuleSetRevisionSummary]
    ruleset_revision_details: list[RuleSetRevisionDetail] = Field(
        default_factory=list
    )
    recall_lexicons: list[RecallLexiconSummary]
    blockers: list[InvestigationBlocker] = Field(default_factory=list)
    next_cursor: StrictStr = ""
    management_url: StrictStr = "/rule-assistant/rulesets?return_to=/investigation"


class RecallPlanPreview(StrictModel):
    strategy: Literal["existing_lexicon", "temporary_terms", "none"]
    lexicon_id: StrictStr = ""
    lexicon_title: StrictStr = ""
    runtime_content_hash: StrictStr = ""
    enabled_main_term_count: StrictInt = Field(default=0, ge=0)
    enabled_main_terms: list[StrictStr] = Field(default_factory=list)
    temporary_terms: list[StrictStr] = Field(default_factory=list)
    source_lexicon_ids: list[StrictStr] = Field(default_factory=list)
    lexicon_content: LexiconContent | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )


class CrawlerAccountConfirmedState(StrictModel):
    status: Literal["active"]
    has_auth_state: Literal[True]
    auth_state_updated_at: StrictStr = ""
    last_validated_at: StrictStr = ""


class ConfirmationPreview(StrictModel):
    upload_manifest: UploadManifest | None = Field(default=None, exclude_if=lambda value: value is None)
    geographic_strategy: Literal["geographic-mention-v1"] | None = None
    geographic_max_rounds: StrictInt | None = Field(default=None, ge=1, le=3)
    relevance_scope: RelevanceScope | None = None
    relevance_scope_state: PublicRelevanceScopeState | None = None

    @model_serializer(mode='wrap')
    def serialize_preview(self, handler):
        payload = handler(self)
        for key in ('relevance_scope', 'relevance_scope_state',
                    'geographic_strategy', 'geographic_max_rounds'):
            if getattr(self, key) is None:
                payload.pop(key, None)
        return payload

    max_post_limit: StrictInt | None = Field(
        default=MAX_SUPPORTED_INVESTIGATION_POSTS,
        ge=1,
        le=MAX_SUPPORTED_INVESTIGATION_POSTS,
    )
    task_settings_revision: int = 0
    requested_parameters: InvestigationTaskParameters | None = None
    effective_parameters: InvestigationTaskParameters | None = None
    estimated_max_contents: StrictInt = Field(default=1, ge=0)
    draft_id: StrictStr
    draft_revision: StrictInt = Field(ge=1)
    title: StrictStr
    objective: StrictStr
    mode: Literal["search", "creator", "detail", "upload"]
    platform: Platform
    resolved_search_terms: list[StrictStr] = Field(default_factory=list)
    # Terms beyond the per-task cap, in original order; never searched.
    unused_search_terms: list[StrictStr] = Field(default_factory=list)
    search_terms_notice: StrictStr = ""
    creator_url: StrictStr = ""
    post_url: StrictStr | None = Field(default=None, exclude_if=lambda value: value is None)
    recall_plan: RecallPlanPreview
    ruleset_revision: RuleSetRevisionSummary | None = None
    temporary_ruleset: TemporaryRuleSetJudgement | None = None
    max_notes: StrictInt = Field(default=1, ge=0)
    max_posts_per_keyword: StrictInt = Field(
        default=1, ge=1
    )
    max_comments_per_post: StrictInt = Field(default=300, ge=0, le=1000)
    get_sub_comment: StrictBool = False
    blockers: list[InvestigationBlocker] = Field(default_factory=list)
    can_confirm: StrictBool


    @model_validator(mode="after")
    def validate_source_preview(self):
        if self.mode == "upload":
            if self.platform != Platform.LOCAL or self.upload_manifest is None:
                raise ValueError("upload preview requires a local manifest")
            if self.max_notes != len(self.upload_manifest.assets) or self.estimated_max_contents != self.max_notes:
                raise ValueError("upload preview must show every file")
        elif self.upload_manifest is not None or self.max_posts_per_keyword > MAX_SUPPORTED_INVESTIGATION_POSTS:
            raise ValueError("invalid platform preview count or uploaded manifest")
        return self


class InvestigationDraftView(StrictModel):
    draft: "InvestigationDraft"
    confirmation_preview: ConfirmationPreview


class AuditConfigRevisionSnapshot(StrictModel):
    source_policy_id: StrictStr = ""
    source_policy_name: StrictStr
    source_policy_version: StrictStr = ""
    audit_config: dict[str, Any]
    knowledge_package_snapshots: list[dict[str, Any]]
    rule_snapshot: dict[str, Any]
    prompt_profile_snapshot: dict[str, Any]
    config_hash: StrictStr


class ResolvedExecutionConfiguration(StrictModel):
    upload_manifest: UploadManifest | None = Field(default=None, exclude_if=lambda value: value is None)
    post_url: StrictStr | None = None
    geographic_plan: dict[str, Any] | None = None
    # Absent on historical snapshots; omit absent fields from canonical hashes.
    auto_analyze: StrictBool | None = None
    collect_comments: StrictBool | None = None
    collect_media: StrictBool | None = None
    max_total_notes: StrictInt | None = Field(
        default=None, ge=1
    )
    search_sort: Literal["general", "most_liked", "latest"] | None = None

    @model_serializer(mode="wrap")
    def serialize_execution(self, handler):
        payload = handler(self)
        for key in (
            "geographic_plan",
            "auto_analyze",
            "collect_comments",
            "collect_media",
            "max_total_notes",
            "search_sort",
        ):
            if payload.get(key) is None:
                payload.pop(key, None)
        if self.crawl_mode != CrawlMode.DETAIL:
            payload.pop("post_url", None)
        return payload

    platform: Platform
    display_name: StrictStr = ""
    crawl_mode: CrawlMode
    keyword: StrictStr = ""
    keyword_source: KeywordSource
    lexicon_category: StrictStr
    library_ids: list[StrictStr]
    capabilities: list[StrictStr]
    scoring_template: ScoringTemplate
    rule_snapshot: dict[str, Any]
    lexicon_keywords: list[StrictStr]
    creator_url: StrictStr = ""
    creator_id: StrictStr = ""
    start_page: StrictInt = Field(ge=1)
    max_notes: StrictInt = Field(ge=1)
    max_comments: StrictInt = Field(ge=0, le=1000)
    max_concurrency: StrictInt = Field(ge=1, le=3)
    max_items_per_minute: StrictInt = Field(ge=1, le=5)
    crawler_account_id: StrictStr | None = None
    crawler_account_display_name: StrictStr = ""
    crawler_account_confirmed_state: CrawlerAccountConfirmedState | None = None
    get_sub_comment: StrictBool
    analyze_limit: StrictInt = Field(ge=0)
    run_crawler: StrictBool
    source_output_id: StrictStr | None = None
    analysis_batch_size: StrictInt = Field(ge=1, le=20)
    prompt_profile_snapshot: dict[str, Any]
    policy_id: StrictStr = ""
    audit_config_revision: AuditConfigRevisionSnapshot

    @model_validator(mode="after")
    def validate_execution_mode(self) -> "ResolvedExecutionConfiguration":
        if self.crawl_mode == CrawlMode.UPLOAD:
            if self.platform != Platform.LOCAL or self.upload_manifest is None:
                raise ValueError("upload execution requires a local manifest")
            if (self.run_crawler or self.source_output_id is not None or self.crawler_account_id
                    or self.crawler_account_display_name or self.crawler_account_confirmed_state is not None
                    or self.collect_comments is not False or self.get_sub_comment or self.max_comments
                    or self.collect_media is not True or self.keyword or self.lexicon_keywords
                    or self.lexicon_category or self.library_ids or self.creator_url or self.creator_id
                    or self.post_url is not None or self.geographic_plan is not None
                    or self.keyword_source != KeywordSource.KEYWORD):
                raise ValueError("upload execution cannot contain platform collection inputs")
            if self.max_notes != len(self.upload_manifest.assets) or self.max_total_notes != self.max_notes or self.analyze_limit != self.max_notes:
                raise ValueError("upload execution must analyze every manifest asset")
            return self
        if self.platform == Platform.LOCAL or self.upload_manifest is not None:
            raise ValueError("local manifest is only allowed in upload execution")
        if self.max_notes > MAX_SUPPORTED_INVESTIGATION_POSTS or (self.max_total_notes or 0) > MAX_SUPPORTED_INVESTIGATION_POSTS:
            raise ValueError("platform execution count exceeds the supported limit")
        if self.crawl_mode == CrawlMode.DETAIL:
            if not self.post_url or validate_post_url(self.platform.value, self.post_url) != self.post_url:
                raise ValueError("detail execution requires a canonical post_url")
            if (self.keyword or self.lexicon_keywords or self.lexicon_category
                    or self.creator_url or self.creator_id or self.geographic_plan is not None
                    or self.keyword_source != KeywordSource.KEYWORD):
                raise ValueError("detail execution cannot contain search, creator or geographic inputs")
            if self.max_notes != 1 or self.max_total_notes != 1 or self.analyze_limit != 1:
                raise ValueError("detail execution requires max_notes=max_total_notes=analyze_limit=1")
            return self
        if self.post_url is not None:
            raise ValueError("post_url is only allowed in detail mode")
        if self.crawl_mode == CrawlMode.CREATOR:
            validated = validate_creator_url(self.platform.value, self.creator_url)
            if self.creator_id != validated:
                raise ValueError("creator_id must match the validated creator_url")
        elif self.creator_url or self.creator_id:
            raise ValueError("creator_url is not allowed in search mode")
        return self


class ConfirmedRecallPlanSnapshot(StrictModel):
    source_edit_ref: StrictStr | None = Field(default=None, pattern=r"^resource-ref:[0-9a-f]{32}$",
                                              exclude_if=lambda value: value is None)
    strategy: Literal["existing_lexicon", "temporary_terms"]
    lexicon_id: StrictStr = ""
    runtime_content_hash: StrictStr = ""
    enabled_main_terms: list[StrictStr] = Field(default_factory=list)
    temporary_terms: list[StrictStr] = Field(default_factory=list)
    source_lexicon_ids: list[StrictStr] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_strategy(self) -> "ConfirmedRecallPlanSnapshot":
        if self.strategy == "existing_lexicon":
            if not self.lexicon_id or not self.runtime_content_hash:
                raise ValueError("existing_lexicon snapshot requires id and hash")
            if not self.enabled_main_terms:
                raise ValueError("existing_lexicon snapshot requires enabled search terms")
            if self.temporary_terms:
                raise ValueError("existing_lexicon snapshot cannot contain temporary terms")
        else:
            if self.lexicon_id or self.runtime_content_hash or self.enabled_main_terms:
                raise ValueError("temporary_terms snapshot cannot contain a lexicon snapshot")
            if not self.temporary_terms:
                raise ValueError("temporary_terms snapshot requires confirmed terms")
        return self


class ConfirmationResolutionV3(StrictModel):
    mode: Literal["search", "creator"]
    platform: Platform
    resolved_search_terms: list[StrictStr] = Field(default_factory=list)
    creator_url: StrictStr = ""
    recall_plan: ConfirmedRecallPlanSnapshot | None = None
    audit_policy: AuditPolicySummary
    ruleset_revision: RuleSetRevisionSummary
    execution: ResolvedExecutionConfiguration
    config_hash: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def validate_resolution(self) -> "ConfirmationResolutionV3":
        if self.execution.crawl_mode == CrawlMode.DETAIL:
            raise ValueError("detail execution requires v4 snapshot")
        if self.mode == "search":
            if not self.resolved_search_terms or self.creator_url or self.recall_plan is None:
                raise ValueError("search resolution requires terms and a recall plan")
        elif self.resolved_search_terms or self.recall_plan is not None or not self.creator_url:
            raise ValueError("creator resolution requires only a creator URL")
        expected = confirmed_configuration_hash(
            {
                "mode": self.mode,
                "platform": self.platform.value,
                "resolved_search_terms": self.resolved_search_terms,
                "creator_url": self.creator_url,
                "recall_plan": (
                    self.recall_plan.model_dump(mode="json")
                    if self.recall_plan is not None
                    else None
                ),
                "audit_policy": self.audit_policy.model_dump(mode="json"),
                "ruleset_revision": self.ruleset_revision.model_dump(mode="json"),
                "execution": self.execution.model_dump(mode="json"),
            }
        )
        if self.config_hash != expected:
            raise ValueError("confirmation resolution config_hash does not match")
        return self


class FrozenRuleSetSource(StrictModel):
    ruleset_revision: RuleSetRevisionSummary | None = None
    temporary_ruleset: TemporaryRuleSetJudgement | None = None
    # Display-only record of terms beyond the per-task cap; outside config_hash.
    unused_search_terms: list[StrictStr] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_source(self) -> "FrozenRuleSetSource":
        if (self.ruleset_revision is None) == (self.temporary_ruleset is None):
            raise ValueError("frozen execution requires exactly one RuleSet source")
        return self

    def source_payload(self) -> dict[str, Any]:
        if self.temporary_ruleset is not None:
            return {"temporary_ruleset": self.temporary_ruleset.model_dump(mode="json")}
        return {"ruleset_revision": self.ruleset_revision.model_dump(mode="json")}

    @model_serializer(mode="wrap")
    def serialize_source(self, handler):
        # Preserve the exact historical formal shape and hash input.
        data = handler(self)
        data.pop("temporary_ruleset" if self.temporary_ruleset is None else "ruleset_revision", None)
        if not self.unused_search_terms:
            data.pop("unused_search_terms", None)
        return data


class ConfirmationResolution(FrozenRuleSetSource):
    requested_parameters: InvestigationTaskParameters | None = None
    mode: Literal["search", "creator", "detail", "upload"]
    platform: Platform
    resolved_search_terms: list[StrictStr] = Field(default_factory=list)
    creator_url: StrictStr = ""
    recall_plan: ConfirmedRecallPlanSnapshot | None = None
    execution: ResolvedExecutionConfiguration
    config_hash: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def validate_resolution(self) -> "ConfirmationResolution":
        if self.mode in {"detail", "upload"} or self.execution.crawl_mode in {CrawlMode.DETAIL, CrawlMode.UPLOAD}:
            if self.mode != self.execution.crawl_mode or self.platform != self.execution.platform:
                raise ValueError("source resolution must match execution mode and platform")
            if self.resolved_search_terms or self.recall_plan is not None or self.creator_url or self.unused_search_terms:
                raise ValueError("source resolution cannot contain recall or creator inputs")
        elif self.mode == "search":
            if not self.resolved_search_terms or self.creator_url or self.recall_plan is None:
                raise ValueError("search resolution requires terms and a recall plan")
        elif self.resolved_search_terms or self.recall_plan is not None or not self.creator_url:
            raise ValueError("creator resolution requires only a creator URL")
        expected = confirmed_configuration_hash(
            {
                "mode": self.mode,
                "platform": self.platform.value,
                "resolved_search_terms": self.resolved_search_terms,
                "creator_url": self.creator_url,
                "recall_plan": (
                    self.recall_plan.model_dump(mode="json")
                    if self.recall_plan is not None
                    else None
                ),
                **self.source_payload(),
                "execution": self.execution.model_dump(mode="json"),
            }
        )
        if self.config_hash != expected:
            raise ValueError("confirmation resolution config_hash does not match")
        if self.temporary_ruleset is not None:
            from .frozen import same_payload, validate_execution_payload
            execution = self.execution.model_dump(mode="json")
            validate_execution_payload(execution)
            provenance = self.temporary_ruleset.model_dump(mode="json", exclude={"content"})
            if not same_payload(execution["rule_snapshot"].get("temporary_ruleset"), provenance):
                raise ValueError("temporary frozen provenance differs from execution")
            if "ruleset_ref" in execution["rule_snapshot"]:
                raise ValueError("temporary execution cannot carry a formal revision")
        return self


class ConfirmedConfigurationSnapshot(StrictModel):
    schema_version: Literal["investigation-run-config-v2"]
    draft_id: StrictStr
    draft_revision: StrictInt = Field(ge=1)
    title: StrictStr
    objective: StrictStr
    draft_configuration: InvestigationConfiguration
    execution: ResolvedExecutionConfiguration

    @field_validator("draft_id", "title", "objective", mode="before")
    @classmethod
    def strip_required_snapshot_text(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @model_validator(mode="after")
    def validate_snapshot_text(self) -> "ConfirmedConfigurationSnapshot":
        if (self.execution.crawl_mode == CrawlMode.DETAIL
                or self.draft_configuration.collection.crawl_mode == CrawlMode.DETAIL):
            raise ValueError("detail execution requires v4 snapshot")
        if self.execution.geographic_plan is not None:
            raise ValueError("geographic plan requires v5 snapshot")
        if not self.draft_id:
            raise ValueError("draft_id must not be blank")
        if not self.title:
            raise ValueError("title must not be blank")
        if not self.objective:
            raise ValueError("objective must not be blank")
        return self


class ConfirmedConfigurationSnapshotV3(StrictModel):
    schema_version: Literal["investigation-run-config-v3"]
    draft_id: StrictStr
    draft_revision: StrictInt = Field(ge=1)
    title: StrictStr
    objective: StrictStr
    mode: Literal["search", "creator"]
    platform: Platform
    resolved_search_terms: list[StrictStr] = Field(default_factory=list)
    creator_url: StrictStr = ""
    recall_plan: ConfirmedRecallPlanSnapshot | None = None
    audit_policy: AuditPolicySummary
    ruleset_revision: RuleSetRevisionSummary
    max_notes: Literal[1]
    execution: ResolvedExecutionConfiguration
    config_hash: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    confirmed_by: StrictStr
    confirmed_at: StrictStr

    @model_validator(mode="after")
    def validate_snapshot(self) -> "ConfirmedConfigurationSnapshotV3":
        if self.execution.geographic_plan is not None:
            raise ValueError("geographic plan requires v5 snapshot")
        ConfirmationResolutionV3.model_validate(
            {
                key: value
                for key, value in self.model_dump(mode="json").items()
                if key
                in {
                    "mode",
                    "platform",
                    "resolved_search_terms",
                    "creator_url",
                    "recall_plan",
                    "audit_policy",
                    "ruleset_revision",
                    "execution",
                    "config_hash",
                }
            }
        )
        if not all(
            value.strip()
            for value in (
                self.draft_id,
                self.title,
                self.objective,
                self.confirmed_by,
                self.confirmed_at,
            )
        ):
            raise ValueError("confirmed snapshot identity fields must not be blank")
        if self.execution.max_notes != 1:
            raise ValueError("confirmed execution max_notes must be 1")
        return self


class ConfirmedConfigurationSnapshotV4(FrozenRuleSetSource):
    requested_parameters: InvestigationTaskParameters | None = None

    @model_serializer(mode="wrap")
    def serialize_snapshot(self, handler):
        payload = handler(self)
        payload.pop("temporary_ruleset" if self.temporary_ruleset is None else "ruleset_revision", None)
        if self.requested_parameters is None:
            payload.pop("requested_parameters", None)
        if not self.unused_search_terms:
            payload.pop("unused_search_terms", None)
        return payload
    schema_version: Literal["investigation-run-config-v4"]
    draft_id: StrictStr
    draft_revision: StrictInt = Field(ge=1)
    title: StrictStr
    objective: StrictStr
    mode: Literal["search", "creator", "detail", "upload"]
    platform: Platform
    resolved_search_terms: list[StrictStr] = Field(default_factory=list)
    creator_url: StrictStr = ""
    recall_plan: ConfirmedRecallPlanSnapshot | None = None
    max_notes: StrictInt = Field(ge=1)
    execution: ResolvedExecutionConfiguration
    config_hash: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    confirmed_by: StrictStr
    confirmed_at: StrictStr

    @model_validator(mode="after")
    def validate_snapshot(self) -> "ConfirmedConfigurationSnapshotV4":
        if self.schema_version != "investigation-run-config-v5" and self.execution.geographic_plan is not None:
            raise ValueError("geographic plan requires v5 snapshot")
        ConfirmationResolution.model_validate(
            {
                key: value
                for key, value in self.model_dump(mode="json").items()
                if key
                in {
                    "mode",
                    "platform",
                    "resolved_search_terms",
                    "unused_search_terms",
                    "creator_url",
                    "recall_plan",
                    "ruleset_revision",
                    "temporary_ruleset",
                    "execution",
                    "config_hash",
                }
            }
        )
        if not all(
            value.strip()
            for value in (
                self.draft_id,
                self.title,
                self.objective,
                self.confirmed_by,
                self.confirmed_at,
            )
        ):
            raise ValueError("confirmed snapshot identity fields must not be blank")
        if self.execution.max_notes != self.max_notes:
            raise ValueError("confirmed max_notes must match frozen execution")
        return self


class ConfirmedConfigurationSnapshotV5(ConfirmedConfigurationSnapshotV4):
    schema_version: Literal["investigation-run-config-v5"]

    @model_validator(mode="after")
    def validate_geographic_snapshot(self):
        from .scope_search_plan import parse_confirmed_scope_search_plan
        raw = self.execution.geographic_plan
        if not raw:
            raise ValueError("v5 requires a confirmed geographic plan")
        identity = dict(raw.get("identity", {}))
        if (identity.get("owner"), identity.get("draft_id"), identity.get("revision")) != (self.confirmed_by, self.draft_id, self.draft_revision):
            raise ValueError("geographic plan differs from confirmed Run identity")
        parse_confirmed_scope_search_plan(raw, expected_identity=identity, expected_digest=raw.get("plan_digest"))
        from .frozen import validate_execution_payload
        validate_execution_payload(self.execution.model_dump(mode="json"))
        return self


def confirmed_configuration_hash(value: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()


def parse_confirmed_configuration_snapshot(
    value: dict[str, Any],
) -> (
    ConfirmedConfigurationSnapshot
    | ConfirmedConfigurationSnapshotV3
    | ConfirmedConfigurationSnapshotV4
    | ConfirmedConfigurationSnapshotV5
):
    if value.get("schema_version") == "investigation-run-config-v5":
        return ConfirmedConfigurationSnapshotV5.model_validate(value)
    if value.get("schema_version") == "investigation-run-config-v4":
        return ConfirmedConfigurationSnapshotV4.model_validate(value)
    if value.get("schema_version") == "investigation-run-config-v3":
        return ConfirmedConfigurationSnapshotV3.model_validate(value)
    return ConfirmedConfigurationSnapshot.model_validate(value)


class CreateDraftCommand(StrictModel):
    title: str = Field(min_length=1, max_length=300)
    objective: str = Field(min_length=1, max_length=4_000)
    configuration: DraftConfiguration

    @field_validator("title", "objective", mode="before")
    @classmethod
    def strip_text(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class UpdateDraftCommand(StrictModel):
    draft_id: str = Field(min_length=1, max_length=160)
    expected_revision: int = Field(ge=1)
    title: str | None = Field(default=None, min_length=1, max_length=300)
    objective: str | None = Field(default=None, min_length=1, max_length=4_000)
    configuration: DraftConfiguration | None = None

    @field_validator("draft_id", "title", "objective", mode="before")
    @classmethod
    def strip_optional_text(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @model_validator(mode="after")
    def require_change(self) -> "UpdateDraftCommand":
        if self.title is None and self.objective is None and self.configuration is None:
            raise ValueError("at least one draft field must be updated")
        return self


class ConfirmAndQueueCommand(StrictModel):
    expected_task_settings_revision: int | None = Field(default=None, ge=0)
    draft_id: str = Field(min_length=1, max_length=160)
    expected_revision: int = Field(ge=1)
    confirmed: StrictBool
    idempotency_key: str = Field(min_length=1, max_length=200)

    @field_validator("draft_id", "idempotency_key", mode="before")
    @classmethod
    def strip_confirmation_text(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class InvestigationDraft(StrictModel):
    id: str
    owner_principal: str = Field(exclude=True)
    status: DraftStatus
    current_revision: int = Field(ge=1)
    title: str
    objective: str
    configuration: DraftConfiguration
    created_by: str
    updated_by: str
    created_at: str
    updated_at: str
    confirmed_revision: int | None = None
    confirmed_by: str = ""
    confirmed_at: str = ""


class InvestigationRun(StrictModel):
    id: str
    owner_principal: str = Field(exclude=True)
    draft_id: str
    draft_revision: int = Field(ge=1)
    idempotency_key: str
    status: RunStatus
    confirmed_configuration: dict[str, Any]
    confirmed_by: str
    confirmed_at: str
    job_id: str = ""
    pipeline_started_at: str = ""
    pipeline_returned_at: str = ""
    report_version_id: str = ""
    report_session_id: str = ""
    error_code: str = ""
    error_message: str = ""
    claimed_by: str = ""
    claim_token: str = ""
    claimed_at: str = ""
    heartbeat_at: str = ""
    recovery_required: bool = False
    created_at: str
    updated_at: str
    started_at: str = ""
    completed_at: str = ""


class ReportGenerationBinding(StrictModel):
    run_id: str
    generation_key: str
    r31_run_id: str = ""
    report_version_id: str = ""
    state: Literal["RESERVED", "STARTED", "PUBLISHED"]
    created_at: str
    updated_at: str


class InvestigationRunProjection(StrictModel):
    run_id: str
    draft_id: str
    draft_revision: int
    status: RunStatus
    job_id: str = ""
    crawl_status: str
    analysis_status: str
    task_stats: dict[str, Any]
    audit_results: list[dict[str, Any]] = Field(default_factory=list)
    logs: list[dict[str, Any]] = Field(default_factory=list)
    available_actions: dict[str, StrictBool] = Field(default_factory=dict)
    recovery_blocker: str = ""
    report_status: str
    report_version_id: str = ""
    report_session_id: str = ""
    error_code: str = ""
    error_message: str = ""
    created_at: str
    updated_at: str
    started_at: str = ""
    completed_at: str = ""
