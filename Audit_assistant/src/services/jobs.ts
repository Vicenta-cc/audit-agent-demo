import { apiRequest, withQuery } from "./apiClient";
import type {
  AuditResult,
  AuditResultDetail,
  DeleteJobResponse,
  JobLog,
  JobsSnapshot,
  JobTaskStats,
  JobRiskSummary,
  MonitorTask,
  MonitorTaskSource,
  RawJob,
  TaskRunMetrics,
  TaskStatsSummary
} from "../types/jobs";

const monitorSnapshotCacheKey = "saasv2:monitor-tasks:snapshot:v3";

export interface CachedJobsSnapshot {
  savedAt: number;
  snapshot: JobsSnapshot;
}

export async function fetchJobsSnapshot(): Promise<JobsSnapshot> {
  const [jobs, auditResultsPayload] = await Promise.all([
    fetchJobs(),
    fetchAuditResults({ limit: 100, sort: "latest", compact: true })
  ]);
  const auditResults = auditResultsPayload.items || [];
  const tasks = mapJobsToMonitorTasks(jobs, auditResults);
  return {
    jobs,
    auditResults,
    tasks,
    stats: computeTaskStats(tasks)
  };
}

export function fetchJobs() {
  return apiRequest<RawJob[]>("/api/jobs");
}

export function fetchJob(jobId: string) {
  return apiRequest<RawJob>(`/api/jobs/${encodeURIComponent(jobId)}`);
}

export interface CreateJobInput {
  display_name: string;
  platform: "xhs" | "dy" | "ks";
  crawl_mode: "search" | "creator";
  keyword: string;
  keyword_source: "keyword" | "lexicon";
  creator_url?: string;
  start_page?: number;
  max_notes?: number;
  max_total_notes?: number;
  max_comments: number;
  collect_comments?: boolean;
  max_concurrency: number;
  max_items_per_minute: number;
  crawler_account_id?: string;
  get_sub_comment?: boolean;
  collect_media?: boolean;
  auto_analyze?: boolean;
  analyze_limit?: number;
  run_crawler: boolean;
  source_output_id?: string | null;
  analysis_batch_size: number;
  policy_id: string;
}

export interface ExistingCrawlerOutput {
  id: string;
  label: string;
}

export function createJob(input: CreateJobInput) {
  return apiRequest<RawJob>("/api/jobs", {
    method: "POST",
    body: JSON.stringify(input)
  });
}

export function createLocalVideoJob(input: {
  video: File;
  displayName: string;
  description?: string;
  policyId: string;
}) {
  const body = new FormData();
  body.append("video", input.video);
  body.append("display_name", input.displayName);
  body.append("title", input.displayName);
  body.append("desc", input.description || "");
  body.append("policy_id", input.policyId);
  return apiRequest<RawJob>("/api/local-video-jobs", { method: "POST", body });
}

export function fetchExistingCrawlerOutputs() {
  return apiRequest<{ outputs?: unknown[] }>("/api/outputs").then((payload) =>
    (payload.outputs || []).flatMap((item) => {
      if (!item || typeof item !== "object") return [];
      const raw = item as Record<string, unknown>;
      const id = String(raw.id || raw.output_id || raw.name || "").trim();
      if (!id) return [];
      return [{ id, label: String(raw.label || raw.name || id) }];
    })
  );
}

export function invalidateJobsSnapshotCache() {
  try {
    window.sessionStorage.removeItem(monitorSnapshotCacheKey);
  } catch {
    // A fresh API request will still run if session storage is unavailable.
  }
}

export function fetchAuditResults(query: {
  jobId?: string;
  afterId?: number;
  offset?: number;
  limit?: number;
  sort?: string;
  decision?: string;
  riskLevel?: string;
  resultCategory?: "high" | "medium" | "review" | "safe";
  authorKey?: string;
  keyword?: string;
  compact?: boolean;
} = {}) {
  const params = {
    job_id: query.jobId,
    after_id: query.afterId,
    offset: query.offset,
    limit: query.limit ?? 1000,
    sort: query.sort ?? "latest",
    decision: query.decision,
    risk_level: query.riskLevel,
    result_category: query.resultCategory,
    author_key: query.authorKey,
    keyword: query.keyword,
    compact: query.compact
  };
  const path = withQuery("/api/audit-results", params);
  return apiRequest<{ items: AuditResult[]; total: number; next_after_id: number }>(path);
}

export function readCachedJobsSnapshot(): CachedJobsSnapshot | null {
  try {
    const value = window.sessionStorage.getItem(monitorSnapshotCacheKey);
    if (!value) return null;
    const cache = JSON.parse(value) as CachedJobsSnapshot;
    return cache?.savedAt && Array.isArray(cache.snapshot?.tasks) ? cache : null;
  } catch {
    return null;
  }
}

export function writeCachedJobsSnapshot(snapshot: JobsSnapshot) {
  try {
    const compactSnapshot: JobsSnapshot = {
      jobs: [],
      auditResults: [],
      stats: snapshot.stats,
      tasks: snapshot.tasks.map((task) => ({
        ...task,
        logs: task.logs.slice(0, 8),
        recentOutputs: task.recentOutputs.slice(0, 5).map(compactAuditResult),
        raw: compactJob(task.raw)
      }))
    };
    window.sessionStorage.setItem(monitorSnapshotCacheKey, JSON.stringify({
      savedAt: Date.now(),
      snapshot: compactSnapshot
    } satisfies CachedJobsSnapshot));
  } catch {
    // Storage may be unavailable or full; live requests continue to work normally.
  }
}

export function fetchAuditResultDetail(resultId: number | string, jobId?: string) {
  return apiRequest<AuditResultDetail>(withQuery(`/api/audit-results/${encodeURIComponent(String(resultId))}`, { job_id: jobId }));
}

export function linkCommentUserRelation(relationContext: Record<string, unknown>, topicTitle: string) {
  return apiRequest<{ relation: Record<string, unknown>; folder: { id: string; title: string }; monitored_user_id: string }>("/api/monitored-users/comment-relation", {
    method: "POST",
    body: JSON.stringify({ relation_context: relationContext, topic_title: topicTitle })
  });
}

export async function addPublisherToFocusUsers(resultId: number, topicTitle: string) {
  if (!Number.isSafeInteger(resultId) || resultId <= 0) throw new Error("缺少有效的审核结果编号，无法加入重点用户");
  const response = await apiRequest<{ item: { id: string }; folder: { id: string; title: string } }>("/api/monitored-users/from-audit-result", {
    method: "POST",
    body: JSON.stringify({ audit_result_id: resultId, topic_title: topicTitle })
  });
  if (!response.item?.id) throw new Error("未取得重点用户编号，请重试");
  if (!response.folder?.id || !response.folder.title) throw new Error("未取得归入主题，请重试");
  return { monitored_user_id: response.item.id, folder: response.folder };
}

export function controlJob(jobId: string, action: string) {
  return apiRequest<RawJob>(`/api/jobs/${encodeURIComponent(jobId)}/control`, {
    method: "POST",
    body: JSON.stringify({ action })
  });
}

export function deleteJob(jobId: string) {
  return apiRequest<DeleteJobResponse>(`/api/jobs/${encodeURIComponent(jobId)}`, {
    method: "DELETE"
  });
}

export function mapJobsToMonitorTasks(jobs: RawJob[], auditResults: AuditResult[]): MonitorTask[] {
  const outputsByJob = new Map<string, AuditResult[]>();
  auditResults.forEach((result) => {
    const jobId = String(result.job_id || "");
    if (!jobId) {
      return;
    }
    const list = outputsByJob.get(jobId) || [];
    list.push(result);
    outputsByJob.set(jobId, list);
  });

  return jobs.map((job) => {
    const outputs = (outputsByJob.get(job.id) || []).filter(isRiskAuditResult);
    const metrics = buildRunMetrics(job.task_stats || {}, job.risk_summary);
    const source = getTaskSource(job);
    const revision = job.current_audit_config_revision;
    const planName = [revision?.source_policy_name || "自定义审核配置", revision?.source_policy_version || ""]
      .join(" ")
      .trim();
    const statusMeta = getStatusMeta(hasActivePhase(job) ? "running" : job.status);

    return {
      id: job.id,
      name: job.display_name || job.keyword || job.input_filename || job.id,
      source,
      sourceLabel: getTaskSourceLabel(source),
      platformLabel: getPlatformLabel(job.platform, job.input_type),
      objectLabel: getObjectLabel(job),
      referencePlan: planName || "自定义审核配置",
      status: statusMeta.label,
      statusTone: statusMeta.tone,
      statusTimeLabel: buildStatusTimeLabel(statusMeta.verb, job.updated_at || job.created_at || ""),
      createdAt: job.created_at || "",
      updatedAt: job.updated_at || job.created_at || "",
      updatedDisplay: formatDateTime(job.updated_at || job.created_at || ""),
      metrics,
      logs: normalizeLogs(job.logs || [], job),
      recentOutputs: outputs.slice(0, 5),
      raw: job
    };
  });
}

export function computeTaskStats(tasks: MonitorTask[]): TaskStatsSummary {
  return {
    runningTasks: tasks.filter((task) => hasActivePhase(task.raw) || isRunningJobStatus(task.raw.status)).length,
    confirmedRiskCount: tasks.every((task) => task.metrics.outputs !== null)
      ? tasks.reduce((total, task) => total + (task.metrics.outputs ?? 0), 0)
      : null,
    liveTaskCount: tasks.filter((task) => task.source === "直播接入").length,
    focusUserTaskCount: tasks.filter((task) => task.source === "重点用户").length,
    platformCrawlTaskCount: tasks.filter((task) => task.source === "平台抓取").length
  };
}

const highRiskValues = new Set(["high", "高", "高危", "高风险"]);
const mediumRiskValues = new Set(["medium", "mid", "中", "中危", "中风险"]);

export function getRiskSeverity(result: AuditResult): "high" | "medium" | null {
  const value = String(result.risk_level || "").trim().toLowerCase();
  if (highRiskValues.has(value)) return "high";
  if (mediumRiskValues.has(value)) return "medium";
  return null;
}

export function isRiskAuditResult(result: AuditResult) {
  return getRiskSeverity(result) !== null;
}

export function getResultTime(result: AuditResult) {
  return result.analyzed_at || result.updated_at || result.created_at || "";
}

export function formatDateTime(value: string) {
  if (!value) {
    return "刚刚";
  }
  return value.replace("T", " ").slice(5, 16);
}

export function getPlatformLabel(platform = "", inputType = "") {
  if (inputType === "local_video") {
    return "本地上传";
  }
  const normalized = platform.toLowerCase();
  if (normalized === "dy" || normalized === "douyin") {
    return "抖音";
  }
  if (normalized === "xhs" || normalized === "xiaohongshu") {
    return "小红书";
  }
  if (normalized === "ks" || normalized === "kuaishou") {
    return "快手";
  }
  return platform || "-";
}

function buildRunMetrics(stats: JobTaskStats, summary?: JobRiskSummary | null): TaskRunMetrics {
  // Resumed batches may include already ingested content; only unique task
  // memberships count as collected content.
  const crawled = toNumber(stats.ingested_count);
  return {
    crawled,
    analyzed: toNumber(stats.completed_analysis_count),
    waiting: toNumber(stats.queued_analysis_count) + toNumber(stats.analyzing_count),
    failed: toNumber(stats.failed_analysis_count),
    // Match the high/medium buckets in task outputs and the risk workbench.
    // A review decision can still carry an identified high/medium risk.
    outputs: summary ? summary.high_count + summary.medium_count : null,
    highRisk: summary ? summary.high_count : null
  };
}

function normalizeLogs(logs: JobLog[], job: RawJob): JobLog[] {
  const items = logs
    .slice()
    .reverse()
    .filter((log) => log.message)
    .slice(0, 8);
  if (items.length) {
    return items;
  }
  return [{
    time: job.updated_at || job.created_at || "",
    level: "info",
    message: "任务已创建"
  }];
}

function getTaskSource(job: RawJob): MonitorTaskSource {
  if (job.input_type === "local_video") {
    return "本地视频";
  }
  const name = `${job.display_name || ""} ${job.keyword || ""}`.toLowerCase();
  if (name.includes("live") || name.includes("直播")) {
    return "直播接入";
  }
  if (job.crawl_mode === "creator") {
    return "重点用户";
  }
  return "平台抓取";
}

function getTaskSourceLabel(source: MonitorTaskSource) {
  if (source === "平台抓取") {
    return "平台内容抓取";
  }
  if (source === "重点用户") {
    return "重点用户监控";
  }
  if (source === "本地视频") {
    return "本地视频分析";
  }
  return "直播监控";
}

function getObjectLabel(job: RawJob) {
  if (job.input_type === "local_video") {
    return job.input_filename || job.display_name || "本地视频";
  }
  if (job.crawl_mode === "creator") {
    const value = job.creator_nickname || job.creator_id || job.creator_url || job.id;
    return `用户尾号 ${tailToken(value)}`;
  }
  const keyword = (job.lexicon_keywords && job.lexicon_keywords.length ? job.lexicon_keywords.join("、") : job.keyword) || job.id;
  return `关键词 ${compactText(keyword, 18)}`;
}

function tailToken(value: string) {
  const cleaned = String(value || "").replace(/\/$/, "");
  if (!cleaned) {
    return "-";
  }
  return cleaned.slice(-10);
}

function compactText(value: string, maxLength: number) {
  return value.length > maxLength ? `${value.slice(0, maxLength)}...` : value;
}

function compactJob(job: RawJob): RawJob {
  return {
    id: job.id,
    status: job.status,
    platform: job.platform,
    crawler_account_id: job.crawler_account_id,
    crawler_account_display_name: job.crawler_account_display_name,
    display_name: job.display_name,
    crawl_mode: job.crawl_mode,
    keyword: job.keyword,
    keyword_source: job.keyword_source,
    lexicon_category: job.lexicon_category,
    library_ids: job.library_ids,
    capabilities: job.capabilities,
    lexicon_keywords: job.lexicon_keywords,
    creator_url: job.creator_url,
    creator_id: job.creator_id,
    creator_nickname: job.creator_nickname,
    run_crawler: job.run_crawler,
    start_page: job.start_page,
    max_notes: job.max_notes,
    max_total_notes: job.max_total_notes,
    max_comments: job.max_comments,
    max_concurrency: job.max_concurrency,
    max_items_per_minute: job.max_items_per_minute,
    get_sub_comment: job.get_sub_comment,
    analyze_limit: job.analyze_limit,
    analysis_batch_size: job.analysis_batch_size,
    input_type: job.input_type,
    input_filename: job.input_filename,
    source_output_id: job.source_output_id,
    created_at: job.created_at,
    updated_at: job.updated_at,
    logs: (job.logs || []).slice(-8),
    task_stats: job.task_stats,
    risk_summary: job.risk_summary,
    investigation: job.investigation,
    crawl_status: job.crawl_status,
    analysis_status: job.analysis_status,
    available_actions: job.available_actions,
    current_audit_config_revision: job.current_audit_config_revision,
    current_audit_config_revision_id: job.current_audit_config_revision_id,
    prompt_profile_snapshot: job.prompt_profile_snapshot,
    error: job.error
  };
}

function compactAuditResult(result: AuditResult): AuditResult {
  return {
    id: result.id,
    audit_result_id: result.audit_result_id,
    job_id: result.job_id,
    content_key: result.content_key,
    note_id: result.note_id,
    content_title: result.content_title,
    title: result.title,
    summary: result.summary,
    primary_risk: result.primary_risk,
    decision: result.decision,
    risk_level: result.risk_level,
    analyzed_at: result.analyzed_at,
    updated_at: result.updated_at,
    created_at: result.created_at
  };
}

function getStatusMeta(status: string): {
  label: MonitorTask["status"];
  tone: MonitorTask["statusTone"];
  verb: string;
} {
  if (status === "completed") {
    return { label: "已完成", tone: "success", verb: "完成于" };
  }
  if (status === "failed") {
    return { label: "失败", tone: "danger", verb: "失败于" };
  }
  if (status === "queued") {
    return { label: "排队中", tone: "info", verb: "排队于" };
  }
  if (["analysis_stopped", "analysis_paused", "crawl_paused"].includes(status)) {
    return { label: "已暂停", tone: "warning", verb: "暂停于" };
  }
  if (["stopped"].includes(status)) {
    return { label: "已停止", tone: "neutral", verb: "停止于" };
  }
  if (["interrupted"].includes(status)) {
    return { label: "已中断", tone: "neutral", verb: "中断于" };
  }
  if (["crawl_pausing", "analysis_stopping", "stopping"].includes(status)) {
    return { label: "停止中", tone: "warning", verb: "更新于" };
  }
  if (status === "analysis_running") {
    return { label: "运行中", tone: "success", verb: "开始于" };
  }
  return { label: "运行中", tone: "success", verb: "开始于" };
}

function buildStatusTimeLabel(verb: string, value: string) {
  return value ? `${verb} ${formatDateTime(value)}` : "";
}

function isRunningJobStatus(status: string) {
  return ["running", "analysis_running", "crawl_pausing", "analysis_stopping", "stopping"].includes(status);
}

function hasActivePhase(job: RawJob) {
  return [job.crawl_status, job.analysis_status].some((phase) =>
    ["queued", "running", "pausing", "stopping"].includes(phase || "")
  );
}

function toNumber(value: unknown) {
  const number = Number(value || 0);
  return Number.isFinite(number) ? number : 0;
}

export function endTask(taskId: string) {
  return apiRequest<{ state: string; decision: string }>(`/api/tasks/${encodeURIComponent(taskId)}/cancel`, { method: "POST" });
}
