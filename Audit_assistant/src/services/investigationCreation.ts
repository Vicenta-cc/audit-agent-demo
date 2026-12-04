import { safeDouyinProfileUrl } from "./focusUsers";
import { API_BASE, apiRequest, withQuery } from "./apiClient";
import { waitForTurn, type InvestigationTurnWaitOptions } from "./investigations";
import type { InvestigationRiskSummary } from "../types/investigation";
import type {
  UploadedAttachment,
  ConfirmationPreview,
  InvestigationDraftConfiguration,
  InvestigationRunProjection,
  InvestigationWorkspaceMessage,
  InvestigationWorkspaceSession,
  InvestigationWorkspaceState,
  PublicInvestigationDraft
} from "../types/investigationCreation";
import type {
  InvestigationTurnAcceptedResponse,
  InvestigationTurnResponse
} from "../types/investigations";
import type { PublishedReportDetail } from "../types/reports";

export interface InvestigationWorkspaceListItem {
  workspace_session_id: string;
  run_id?: string;
  title: string;
  updated_at: string;
  run_status: string;
  presentation_stage: string;
  read_error?: string;
  risk_summary?: InvestigationRiskSummary;
}

export async function listInvestigationWorkspaces() {
  const items: InvestigationWorkspaceListItem[] = [];
  let hasMore = true;
  while (hasMore) {
    const page = await apiRequest<{ items: InvestigationWorkspaceListItem[]; has_more: boolean }>(
      withQuery("/api/investigation-workspaces", { limit: 50, offset: items.length })
    );
    items.push(...page.items);
    hasMore = page.has_more && page.items.length > 0;
  }
  return items;
}

export function createInvestigationWorkspace(workspaceKey: string, monitoredUserId?: string, profileTarget?: { display_name: string; profile_url: string }) {
  return apiRequest<InvestigationWorkspaceSession>("/api/investigation-workspaces", {
    method: "POST",
    body: JSON.stringify({ workspace_key: workspaceKey, monitored_user_id: monitoredUserId, profile_target: profileTarget })
  });
}

export interface ProfileInvestigationTarget {
  name: string;
  platform: string;
  profileUrl: string;
  monitoredUserId?: string;
}

export type OpenProfileInvestigation = (target: ProfileInvestigationTarget) => Promise<void>;

export function initialTargetPrompt(target: { display_name: string; profile_url: string }) {
  return `请调查「${target.display_name}」的抖音主页：${target.profile_url}`;
}

// All account entry points use the same workspace API and editable first message.
export async function createProfileInvestigation(target?: ProfileInvestigationTarget) {
  const profileUrl = target ? safeDouyinProfileUrl(target.profileUrl) : "";
  if (target && !["抖音", "dy", "douyin"].includes(target.platform)) {
    throw new Error("当前仅支持从抖音账号主页发起调查。");
  }
  if (target && !profileUrl) {
    throw new Error("当前账号缺少可用的抖音主页链接，无法发起调查。");
  }
  const workspace = await createInvestigationWorkspace("", target?.monitoredUserId,
    target && !target.monitoredUserId ? { display_name: target.name, profile_url: profileUrl } : undefined);
  let prompt = "";
  if (target) {
    // Keep the server's ownership check and canonical identity for monitored accounts.
    const verified = workspace.monitored_target;
    if (!verified || !safeDouyinProfileUrl(verified.profile_url) || (target.monitoredUserId
      ? verified.id !== target.monitoredUserId : safeDouyinProfileUrl(verified.profile_url) !== profileUrl)) {
      throw new Error("新调查未返回当前账号的主页，请重新加载后重试。");
    }
    prompt = initialTargetPrompt(verified);
  }
  return { workspace, prompt };
}

export function getInvestigationWorkspace(workspaceSessionId: string) {
  return apiRequest<InvestigationWorkspaceSession>(
    `/api/investigation-workspaces/${encodeURIComponent(workspaceSessionId)}`
  );
}

export function listInvestigationWorkspaceMessages(workspaceSessionId: string) {
  return apiRequest<InvestigationWorkspaceMessage[]>(
    `/api/investigation-workspaces/${encodeURIComponent(workspaceSessionId)}/messages`
  );
}

export function getInvestigationWorkspaceState(workspaceSessionId: string) {
  return apiRequest<InvestigationWorkspaceState>(
    `/api/investigation-workspaces/${encodeURIComponent(workspaceSessionId)}/state`
  );
}

export function sendInvestigationCreationTurn(
  workspaceSessionId: string,
  request: { clientMessageId: string; content: string; attachmentIds?: string[] }
) {
  return apiRequest<InvestigationTurnAcceptedResponse>(
    `/api/investigation-workspaces/${encodeURIComponent(workspaceSessionId)}/turns`,
    {
      method: "POST",
      body: JSON.stringify({
        client_message_id: request.clientMessageId,
        content: request.content,
        ...(request.attachmentIds?.length ? { attachment_ids: request.attachmentIds } : {})
      })
    }
  );
}

export async function uploadInvestigationAttachment(
  workspaceSessionId: string, file: File, idempotencyKey: string, signal?: AbortSignal
): Promise<UploadedAttachment> {
  const body = new FormData();
  body.append("file", file);
  const result = await apiRequest<{ attachment: UploadedAttachment }>(
    `/api/investigation-workspaces/${encodeURIComponent(workspaceSessionId)}/attachments`,
    { method: "POST", body, headers: { "Idempotency-Key": idempotencyKey }, signal }
  );
  return result.attachment;
}

export function investigationAttachmentUrl(workspaceSessionId: string, attachmentId: string) {
  return `${API_BASE()}/api/investigation-workspaces/${encodeURIComponent(workspaceSessionId)}/attachments/${encodeURIComponent(attachmentId)}`;
}

export function waitForInvestigationCreationTurn(
  turnId: string,
  options: InvestigationTurnWaitOptions = {}
) {
  return waitForTurn(
    turnId,
    {
      statusPath: `/api/investigation-workspace-turns/${encodeURIComponent(turnId)}`,
      eventPath: `/api/investigation-workspace-turns/${encodeURIComponent(turnId)}/events`
    },
    options
  );
}

export function resumeInvestigationCreationTurn(turnId: string) {
  return apiRequest<InvestigationTurnAcceptedResponse>(
    `/api/investigation-workspace-turns/${encodeURIComponent(turnId)}/resume`,
    { method: "POST" }
  );
}

export function queryInvestigationOptions(query: {
  domainHint?: string;
  mode?: "search" | "creator";
  platform?: string;
} = {}) {
  return apiRequest(withQuery("/api/investigation-options", {
    domain_hint: query.domainHint,
    mode: query.mode,
    platform: query.platform
  }));
}

export function getInvestigationDraft(draftId: string) {
  return apiRequest<PublicInvestigationDraft>(
    `/api/investigation-drafts/${encodeURIComponent(draftId)}`
  );
}

export function getConfirmationPreview(draftId: string) {
  return apiRequest<ConfirmationPreview>(
    `/api/investigation-drafts/${encodeURIComponent(draftId)}/confirmation-preview`
  );
}

export function generateInvestigationConfirmationPreview(
  workspaceSessionId: string,
  request: { clientMessageId: string; draftId: string; expectedRevision: number }
) {
  return apiRequest<InvestigationTurnResponse>(
    `/api/investigation-workspaces/${encodeURIComponent(workspaceSessionId)}/confirmation-preview`,
    {
      method: "POST",
      body: JSON.stringify({
        client_message_id: request.clientMessageId,
        draft_id: request.draftId,
        expected_revision: request.expectedRevision
      })
    }
  );
}

export function updateInvestigationDraft(
  draftId: string,
  request: {
    expectedRevision: number;
    title: string;
    objective: string;
    configuration: InvestigationDraftConfiguration;
  }
) {
  return apiRequest<PublicInvestigationDraft>(
    `/api/investigation-drafts/${encodeURIComponent(draftId)}`,
    {
      method: "PATCH",
      body: JSON.stringify({
        expected_revision: request.expectedRevision,
        title: request.title,
        objective: request.objective,
        configuration: request.configuration
      })
    }
  );
}

export function saveInvestigationDraftLexicon(
  draftId: string,
  request: { expectedRevision: number; operationId: string }
) {
  return apiRequest<{
    status: "saved";
    resource_id: string;
    version: number;
    search_terms: string[];
  }>(`/api/investigation-drafts/${encodeURIComponent(draftId)}/save-lexicon`, {
    method: "POST",
    body: JSON.stringify({
      expected_revision: request.expectedRevision,
      operation_id: request.operationId
    })
  });
}

export function saveInvestigationDraftRuleset(
  draftId: string,
  request: { expectedRevision: number; operationId: string }
) {
  return apiRequest<{ status: "saved"; resource_id: string; version: number }>(
    `/api/investigation-drafts/${encodeURIComponent(draftId)}/save-ruleset`, {
      method: "POST",
      body: JSON.stringify({ expected_revision: request.expectedRevision, operation_id: request.operationId })
    }
  );
}

export function confirmAndQueueInvestigation(
  draftId: string,
  request: { expectedRevision: number; idempotencyKey: string; taskSettingsRevision?: number }
) {
  return apiRequest<InvestigationRunProjection>(
    `/api/investigation-drafts/${encodeURIComponent(draftId)}/confirm-and-queue`,
    {
      method: "POST",
      headers: { "Idempotency-Key": request.idempotencyKey },
      body: JSON.stringify({
        expected_revision: request.expectedRevision,
        expected_task_settings_revision: request.taskSettingsRevision,
        confirmed: true
      })
    }
  );
}

export function getInvestigationRun(runId: string) {
  return apiRequest<InvestigationRunProjection>(
    `/api/investigation-runs/${encodeURIComponent(runId)}`
  );
}

export function getInvestigationWorkspacePublishedReport(
  workspaceSessionId: string,
  runId: string
) {
  return apiRequest<PublishedReportDetail>(
    `/api/investigation-workspaces/${encodeURIComponent(workspaceSessionId)}`
      + `/runs/${encodeURIComponent(runId)}/published-report`
  );
}

export function sendInvestigationWorkspaceReportTurn(
  workspaceSessionId: string,
  runId: string,
  request: { clientMessageId: string; content: string }
) {
  return apiRequest<{ turn_id: string; status: "running"; updated_at: string }>(
    `/api/investigation-workspaces/${encodeURIComponent(workspaceSessionId)}`
      + `/runs/${encodeURIComponent(runId)}/report-turns`,
    {
      method: "POST",
      body: JSON.stringify({
        client_message_id: request.clientMessageId,
        content: request.content
      })
    }
  );
}

export function waitForInvestigationWorkspaceReportTurn(
  workspaceSessionId: string,
  runId: string,
  turnId: string,
  options: InvestigationTurnWaitOptions = {}
) {
  const base = `/api/investigation-workspaces/${encodeURIComponent(workspaceSessionId)}`
    + `/runs/${encodeURIComponent(runId)}/report-turns/${encodeURIComponent(turnId)}`;
  return waitForTurn(
    turnId,
    { statusPath: base, eventPath: `${base}/events` },
    options
  );
}

export function resumeInvestigationWorkspaceReportTurn(
  workspaceSessionId: string,
  runId: string,
  turnId: string
) {
  return apiRequest<{ turn_id: string; status: "running" }>(
    `/api/investigation-workspaces/${encodeURIComponent(workspaceSessionId)}`
      + `/runs/${encodeURIComponent(runId)}/report-turns/${encodeURIComponent(turnId)}/resume`,
    { method: "POST" }
  );
}

/** A verified UI choice; this does not create a conversation turn. */
export function updateInvestigationRelevanceScope(
  workspaceSessionId: string,
  draftId: string,
  request: { expectedRevision: number; operationId: string; targetText: string; clarificationTargetText?: string }
) {
  return apiRequest<PublicInvestigationDraft>(
    `/api/investigation-workspaces/${encodeURIComponent(workspaceSessionId)}/drafts/${encodeURIComponent(draftId)}/relevance-scope`,
    { method: "POST", body: JSON.stringify({ expected_revision: request.expectedRevision,
      operation_id: request.operationId, target_text: request.targetText,
      ...(request.clarificationTargetText ? { clarification_target_text: request.clarificationTargetText } : {}) }) }
  );
}

export function getGeographicSelection(runId: string, offset = 0, tier?: import('../types/investigationCreation').GeographicTier) {
  return apiRequest<import('../types/investigationCreation').GeographicSelectionPage>(
    withQuery(`/api/investigation-runs/${encodeURIComponent(runId)}/geographic-selection`, { offset, limit: 50, tier })
  );
}
