import type {
  InvestigationActivityEvent,
  InvestigationTurnResponse
} from "./investigations";

export type InvestigationPlatform = "xhs" | "dy" | "ks" | "wb";
export type InvestigationCreationPlatform = InvestigationPlatform | "local";

export interface UploadedMediaAsset {
  id: string;
  filename: string;
  media_type: "image" | "video";
  content_type: string;
  size: number;
  sha256: string;
}

export interface UploadedAttachment extends UploadedMediaAsset {
  status: "ready";
  created_at: string;
}

export interface UploadManifest {
  session_id: string;
  assets: UploadedMediaAsset[];
}
export type InvestigationRunStatus =
  | "QUEUED"
  | "RUNNING"
  | "AUDIT_COMPLETED"
  | "REPORT_GENERATING"
  | "PUBLISHED"
  | "FAILED"
  | "INTERRUPTED";

export interface InvestigationBlocker {
  code: string;
  message: string;
  resource_type: string;
  resource_id: string;
  latest_safe_summary: Record<string, unknown>;
  management_url: string;
}

export interface RuleSetRevisionSummary {
  id: string;
  ruleset_id: string;
  name: string;
  domain: string;
  version: number;
  content_hash: string;
  enabled_rule_count: number;
}

export interface InvestigationPlatformOption {
  id: InvestigationCreationPlatform;
  name: string;
  available: boolean;
}

export interface RecallLexiconSummary {
  id: string;
  title: string;
  risk_label: string;
  enabled_main_term_count: number;
  runtime_content_hash: string;
  enabled_main_terms: string[];
  available: boolean;
}

export interface TemporaryRuleSetJudgement {
  strategy: "temporary_ruleset";
  proposal_id: string;
  proposal_version: number;
  content_hash: string;
  content: {
    name: string;
    domain: string;
    audit_goal: string;
    categories: { rules: { enabled: boolean; [key: string]: unknown }[]; [key: string]: unknown }[];
    [key: string]: unknown;
  };
}

export interface InvestigationDraftSuggestion {
  title: string;
  objective: string;
  mode: "search" | "creator" | "detail" | "upload";
  post_url?: string;
  creator_url: string;
  platform_options: InvestigationPlatformOption[];
  selected_platform: InvestigationCreationPlatform;
  search_terms: string[];
  ruleset_revision: RuleSetRevisionSummary | null;
  temporary_ruleset?: TemporaryRuleSetJudgement | null;
  recall_lexicons: RecallLexiconSummary[];
}

export interface InvestigationTaskParameters {
  crawler_account_id?: string | null;
  search_sort?: "general" | "most_liked" | "latest";
  start_page: number;
  max_notes: number;
  max_total_notes: number;
  max_comments: number;
  collect_comments: boolean;
  get_sub_comment: boolean;
  collect_media: boolean;
  max_items_per_minute: number;
  max_concurrency: number;
  auto_analyze: boolean;
  analyze_limit: number;
  analysis_batch_size: number;
}

export interface DraftLexiconEntry {
  id: string;
  term: string;
  kind: "main" | "variant" | "tag";
  parent_id: string;
  enabled: boolean;
  platform: string;
  match_type: string;
  risk_level: string;
  note: string;
}

export interface DraftLexiconContent {
  title: string;
  risk_label: string;
  description?: string;
  entries: DraftLexiconEntry[];
}

export type RelevanceSelectionPolicy = "local_only" | "local_first_with_supplement";

export interface RelevanceScope {
  schema_version: "geo-scope-v1";
  target: { name: string; aliases: string[] };
  province: { name: string; aliases: string[] };
  topic: null;
  selection_policy: RelevanceSelectionPolicy;
  content_unit: "parent_post_event";
}

/** Public display projection only; provenance remains on the server. */
export interface RelevanceScopeState {
  status: "resolved" | "pending" | "cleared";
  target_text?: string | null;
  reason?: string;
  candidates: Array<{
    name: string;
    level: string;
    kind: string;
    province_name: string;
  }>;
  selection_policy?: RelevanceSelectionPolicy | null;
}

export interface InvestigationDraftConfiguration {
  relevance_scope?: RelevanceScope | null;
  relevance_scope_state?: RelevanceScopeState;
  task_parameters?: InvestigationTaskParameters;
  schema_version: "investigation-draft-config-v4";
  platform: InvestigationCreationPlatform;
  investigation:
    | {
        mode: "search";
        recall_plan:
          | {
              strategy: "temporary_terms";
              terms: string[];
              source_lexicon_ids: string[];
              lexicon_content?: DraftLexiconContent | null;
            }
          | {
              strategy: "existing_lexicon";
              lexicon_id: string;
              expected_runtime_content_hash: string;
              enabled_main_terms?: string[];
            };
      }
    | { mode: "creator"; creator_url: string }
    | { mode: "detail"; post_url: string }
    | { mode: "upload"; upload_manifest: UploadManifest };
  judgement: TemporaryRuleSetJudgement | {
    strategy: "existing_ruleset";
    ruleset_revision_id: string;
    expected_ruleset_version: number;
    expected_ruleset_content_hash: string;
  };
}

export interface PublicInvestigationDraft {
  id: string;
  status: "DRAFT" | "QUEUED";
  current_revision: number;
  title: string;
  objective: string;
  configuration: InvestigationDraftConfiguration;
  created_at: string;
  updated_at: string;
  confirmed_revision: number | null;
  confirmed_at: string;
}

export interface ConfirmationPreview {
  upload_manifest?: UploadManifest;
  geographic_strategy?: string;
  geographic_max_rounds?: number;
  relevance_scope?: RelevanceScope | null;
  relevance_scope_state?: RelevanceScopeState;
  max_post_limit?: number | null;
  task_settings_revision?: number;
  requested_parameters?: InvestigationTaskParameters;
  effective_parameters?: InvestigationTaskParameters;
  estimated_max_contents?: number;
  draft_id: string;
  draft_revision: number;
  title: string;
  objective: string;
  mode: "search" | "creator" | "detail" | "upload";
  post_url?: string;
  platform: InvestigationCreationPlatform;
  resolved_search_terms: string[];
  unused_search_terms?: string[];
  search_terms_notice?: string;
  creator_url: string;
  recall_plan: {
    strategy: "existing_lexicon" | "temporary_terms" | "none";
    lexicon_id: string;
    lexicon_title: string;
    enabled_main_term_count: number;
    enabled_main_terms: string[];
    temporary_terms: string[];
    source_lexicon_ids: string[];
    lexicon_content?: DraftLexiconContent | null;
  };
  ruleset_revision: RuleSetRevisionSummary | null;
  temporary_ruleset?: TemporaryRuleSetJudgement | null;
  max_notes: number;
  max_posts_per_keyword?: number;
  max_comments_per_post?: number;
  get_sub_comment?: boolean;
  blockers: InvestigationBlocker[];
  can_confirm: boolean;
}

export interface InvestigationDraftArtifact {
  artifact_type: "investigation_draft";
  presentation_stage: "suggestion" | "confirmation";
  draft_id: string;
  draft_revision: number;
  draft: PublicInvestigationDraft;
  confirmation_preview: ConfirmationPreview;
  suggestion: InvestigationDraftSuggestion | null;
}

export interface InvestigationRunProjection {
  run_id: string;
  draft_id: string;
  draft_revision: number;
  status: InvestigationRunStatus;
  job_id: string;
  crawl_status: string;
  analysis_status: string;
  recovery_blocker?: string;
  task_stats: Record<string, unknown>;
  audit_results: CompletedAuditResult[];
  logs?: Array<{
    time?: string;
    stage?: string;
    level?: "info" | "warning" | "error" | string;
    message?: string;
  }>;
  available_actions?: {
    finish_collection?: boolean;
    resuming?: boolean;
    finishing_collection?: boolean;
    end_task?: boolean;
    ending?: boolean;
    ended?: boolean;
    pause_crawl?: boolean;
    resume_crawl?: boolean;
    pause_analysis?: boolean;
    resume_analysis?: boolean;
    stop_analysis?: boolean;
    backfill_analysis?: boolean;
    delete_job?: boolean;
  };
  /** Includes "no_content": triage found nothing suspicious, so no report is generated (analysis_status is "no_content" too). */
  report_status: string;
  report_version_id: string;
  error_code: string;
  error_message: string;
  created_at: string;
  updated_at: string;
  started_at: string;
  completed_at: string;
}

export interface CompletedAuditEvidence {
  evidence_id: string;
  evidence_type: string;
  content: string;
  translation: string;
  explanation: string;
}

export interface CompletedAuditResult {
  audit_result_id: string;
  content_key: string;
  platform: string;
  content_title: string;
  author_display_name: string;
  decision: string;
  risk_level: string;
  summary: string;
  analyzed_at: string;
  evidence: CompletedAuditEvidence[];
}

export interface InvestigationRunArtifact {
  artifact_type: "investigation_run";
  run_id: string;
  run: InvestigationRunProjection;
}

export interface GeneratedRuleSetContent {
  name: string;
  audit_goal: string;
  general_exemptions: { exemption_id: string; name: string; condition: string }[];
  categories: {
    category_id: string; name: string; description: string;
    rules: {
      rule_id: string; name: string; enabled: boolean;
      hit_condition: string; suggested_risk_level: string;
      adjudication_notes: string; application_stages: string[];
      rule_exemptions: { exemption_id: string; name: string; condition: string }[];
    }[];
  }[];
}

export interface RuleSetProposalPresentation {
  presentation_id?: string | null;
  assistant_message_id: string;
  text: string;
  snapshot?: { version: number; content: GeneratedRuleSetContent };
}

export type InvestigationConversationArtifact = (
  | InvestigationDraftArtifact
  | InvestigationRunArtifact
  | { artifact_type: "ruleset_proposal_presentation" }
) & { proposal_presentations?: RuleSetProposalPresentation[] };

export interface InvestigationWorkspaceSession {
  monitored_target?: { id: string; display_name: string; profile_url: string } | null;
  workspace_session_id: string;
  status: "active" | "closed";
  created_at: string;
  updated_at: string;
}

export interface InvestigationWorkspaceMessage {
  attachments?: UploadedAttachment[];
  message_id: string;
  turn_id: string;
  role: "user" | "assistant";
  content: string;
  artifact?: InvestigationConversationArtifact | null;
  sequence: number;
  created_at: string;
}

export interface InvestigationRound {
  round_number: number;
  label: string;
  draft_id: string;
  title: string;
  draft_revision: number;
  draft_status: string;
  run: InvestigationRunProjection | null;
}

export interface RegionSelectionHistoryEntry {
  event_id: string;
  draft_id: string;
  previous_revision: number;
  revision: number;
  after_sequence: number;
  created_at: string;
  question: string;
  previous_target: { name: string; aliases?: string[] } | null;
  previous_state: RelevanceScopeState | null;
  selected_target: { name: string; aliases?: string[] };
  selected_province: { name: string; aliases?: string[] };
}

export interface InvestigationWorkspaceState {
  region_selection_history?: RegionSelectionHistoryEntry[];
  multi_round_enabled?: boolean;
  rounds?: InvestigationRound[];
  resource_continuity_enabled?: boolean;
  workspace: InvestigationWorkspaceSession;
  messages: InvestigationWorkspaceMessage[];
  latest_turn: InvestigationTurnResponse | null;
  draft_artifact: InvestigationDraftArtifact | null;
  run: InvestigationRunProjection | null;
  report_messages: InvestigationWorkspaceMessage[];
  latest_report_turn: InvestigationTurnResponse | null;
  activity_events: InvestigationActivityEvent[];
  creation_answer_draft?: import("./investigations").InvestigationAnswerDraft | null;
  report_answer_draft?: import("./investigations").InvestigationAnswerDraft | null;
}

export type GeographicTier = 'local' | 'province_unknown' | 'ip_only' | 'other_region' | 'unresolved' | 'conflict';
export interface GeographicQueryProgress {
  logical_query_id: string;
  query: string;
  round_index: number;
  max_rounds: number;
  status: string;
  end_reason?: string | null;
}
export interface GeographicSelectionPage {
  geographic_strategy?: string;
  run_id: string;
  status: 'pending' | 'not_applicable' | 'ready' | 'empty' | 'incomplete';
  reason?: string;
  summary?: {
    queries?: GeographicQueryProgress[];
    candidate_occurrences: number;
    geographic_evaluation_pending?: number;
    reserved: number;
    collected: number;
    handed_off: number;
    collected_not_delivered: number;
    unfinished_queries: string[];
    reasons: string[];
  };
  items: Array<{
    occurrence_id: string;
    query_id: string;
    content_key: string;
    rank: number;
    source_keyword: string;
    round_index?: number;
    geo_tier: GeographicTier | null;
    geo_status: string | null;
    evaluation_status?: string | null;
    pending_reason?: string | null;
    risk_band: string | null;
    risk_score: number | null;
  }>;
  total: number;
  offset: number;
  limit: number;
}
