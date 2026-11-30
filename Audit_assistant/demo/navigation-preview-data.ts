import type { AuditResult, RawJob } from "../src/types/jobs";
import { getRiskLevel } from "../src/features/task-outputs/taskOutputUtils";
import { handlePreviewInvestigation, installPreviewInvestigationEvents } from "./focus-investigation-api";

export const previewTime = "2026-11-30T16:50:00+08:00";
export const previewJobs: RawJob[] = [
  { id: "demo-completed", display_name: "城市文旅内容专项调查", status: "completed", crawl_status: "completed", analysis_status: "completed", platform: "dy", crawl_mode: "search", keyword: "城市文旅", run_crawler: true, task_stats: { ingested_count: 1280, completed_analysis_count: 1280, queued_analysis_count: 0, failed_analysis_count: 0 } },
  { id: "demo-running", display_name: "直播营销内容持续监控", status: "running", crawl_status: "running", analysis_status: "running", platform: "dy", crawl_mode: "search", keyword: "直播营销", run_crawler: true, task_stats: { ingested_count: 120, completed_analysis_count: 86, queued_analysis_count: 30, analyzing_count: 4, pending_analysis_count: 30, failed_analysis_count: 0 } },
  { id: "demo-incomplete", display_name: "品牌话题传播调查", status: "interrupted", crawl_status: "interrupted", analysis_status: "analysis_stopped", platform: "xhs", crawl_mode: "search", keyword: "品牌话题", run_crawler: true, task_stats: { ingested_count: 60, completed_analysis_count: 42, queued_analysis_count: 12, analyzing_count: 0, pending_analysis_count: 18, failed_analysis_count: 6 } }
].map(job => ({ ...job, created_at: "2026-11-30T09:00:00+08:00", updated_at: previewTime,
  available_actions: { delete_job: false }, logs: [{ time: previewTime, level: "info", message: "本地示例数据；统计覆盖该任务全部已产出结果。" }] }));

const titles = ["城市周末漫游：老街里的新发现", "本地文旅推荐，评论区在讨论什么", "街区焕新记录与公众反馈", "直播优惠宣传与消费体验", "游客分享：从车站到景区的一天", "短视频话题下的不同观点"];
export const previewOutputs: AuditResult[] = previewJobs.flatMap((job, taskIndex) =>
  Array.from({ length: job.task_stats!.completed_analysis_count! }, (_, index) => {
    const high = taskIndex === 0 ? 18 : taskIndex === 1 ? 3 : 2;
    const medium = taskIndex === 0 ? 37 : taskIndex === 1 ? 5 : 4;
    const review = taskIndex === 0 ? 25 : taskIndex === 1 ? 6 : 3;
    const level = index < high ? "high" : index < high + medium ? "medium" : index < high + medium + review ? "low" : "none";
    const risk = level === "high" || level === "medium";
    const id = 61000 + taskIndex * 2000 + index;
    return { id, audit_result_id: id, job_id: job.id, content_key: `preview-${id}`, platform: job.platform,
      title: `${titles[index % titles.length]} · 示例 ${index + 1}`, desc: "此内容为导航与统计口径演示数据，不对应真实账号或真实审核结论。", summary: risk ? "评论区存在需进一步核验的表达，建议结合原始上下文研判。" : "结合当前示例中的已分析内容展示结果。",
      risk_level: level, decision: risk ? "reject" : level === "low" ? "review" : "pass", audit_completion_status: "completed", manual_review_required: level === "low",
      risk_score: level === "high" ? 86 : level === "medium" ? 58 : level === "low" ? 25 : 0,
      analyzed_at: previewTime, created_at: previewTime, author: { nickname: `示例创作者 ${index % 16 + 1}`, sec_uid: `preview-author-${id}` },
      evidence_items: risk ? [{ evidence_id: `text-${id}`, primary_modality: "text", text: "示例证据：需结合完整语境核验的评论表达。", reason: "本地模拟内容，用于预览既有证据面板。", risk_library_id: "demo-comment", risk_library_label: "评论表达" }] : [],
      comments: [{ comment_id: `comment-${id}`, nickname: "示例用户", profile_url: `https://www.douyin.com/user/preview-comment-${id}`, content: "希望分享更多真实体验，也欢迎补充完整背景。", audit_status: "completed", risk_level: "none" }], comments_count: 1
    };
  })
);
export function summarize(items: AuditResult[]) {
  const high_count = items.filter(item => item.risk_level === "high").length;
  const medium_count = items.filter(item => item.risk_level === "medium").length;
  const review_count = items.filter(item => item.decision === "review").length;
  return { total_count: items.length, risk_count: high_count + medium_count, high_count, medium_count, low_count: 0, review_count, no_risk_count: items.filter(item => item.decision === "pass").length };
}
for (const job of previewJobs) {
  const summary = summarize(previewOutputs.filter(item => item.job_id === job.id));
  job.risk_summary = { status: summary.risk_count ? "risk" : "safe", risk_count: summary.risk_count, review_count: summary.review_count, high_count: summary.high_count, medium_count: summary.medium_count, low_count: 0 };
}

export async function seedPreviewInvestigations() {
  const base = "https://preview.invalid";
  const response = handlePreviewInvestigation(new URL("/api/investigation-workspaces", base), "GET", "")!;
  const existing = (await response.json()).items as Array<{ workspace_session_id: string; title: string }>;
  let activeId = "";
  for (const title of ["直播营销内容持续监控（模拟示例）", "城市文旅内容专项调查（模拟示例）"]) {
    const found = existing.find(item => item.title === title);
    if (found) { activeId = found.workspace_session_id; continue; }
    const created = await handlePreviewInvestigation(new URL("/api/investigation-workspaces", base), "POST", "{}")!.json();
    activeId = created.workspace_session_id;
    handlePreviewInvestigation(new URL(`/api/investigation-workspaces/${encodeURIComponent(activeId)}/turns`, base), "POST", JSON.stringify({ content: title, client_message_id: `navigation-seed:${activeId}` }));
  }
  previewJobs[0].investigation = { workspace_session_id: activeId, workspace_title: "城市文旅内容专项调查（模拟示例）",
    round_number: 2, round_title: "城市文旅内容补充调查" };
  previewJobs[2].investigation = { workspace_session_id: activeId, workspace_title: "城市文旅内容专项调查（模拟示例）",
    round_number: 1, round_title: "城市文旅内容第一轮调查" };
  return activeId;
}

export function installPreviewApi({ failWorkspaceCreationOnce = false } = {}) {
  const focusedPublishers = new Map<string, AuditResult>();
  const focusTopics = new Map<string, { id: string; title: string; region: string; members: string[] }>();
  const taskTopics = new Map<string, string>();
  const relations = new Map<string, Record<string, unknown>[]>();
  const focusAccount = (id: string, result: AuditResult) => ({ id, platform: result.platform,
    display_name: result.author?.nickname, profile_url: result.platform === "dy" ? `https://www.douyin.com/user/${result.author?.sec_uid}` : "", author: result.author, source_job_id: result.job_id,
    source_audit_result_id: result.id, suspected_related_accounts: relations.get(id) || [] });
  // This standalone preview uses a dedicated origin; discard only its monitor snapshots.
  try {
    for (const key of ["saasv2:monitor-tasks:snapshot:v1", "saasv2:monitor-tasks:snapshot:v2", "saasv2:monitor-tasks:snapshot:v3"]) window.sessionStorage.removeItem(key);
  } catch { /* File previews may not provide sessionStorage. */ }
  const json = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status, headers: { "Content-Type": "application/json" } });
  window.XHS_AUDIT_API_BASE = "https://preview.invalid";
  installPreviewInvestigationEvents();
  window.fetch = async (input, options) => {
    const request = input instanceof Request ? input : null;
    const url = new URL(request?.url ?? String(input), window.XHS_AUDIT_API_BASE);
    const method = (options?.method ?? request?.method ?? "GET").toUpperCase();
    const body = typeof options?.body === "string" ? options.body : request ? await request.text() : "";
    if (failWorkspaceCreationOnce && method === "POST" && url.pathname === "/api/investigation-workspaces") {
      failWorkspaceCreationOnce = false;
      return json({ detail: "模拟服务暂不可用" }, 503);
    }
    const conversation = handlePreviewInvestigation(url, method, body, [...focusedPublishers].map(([id, result]) => {
      const account = focusAccount(id, result);
      return { id, name: account.display_name || "示例创作者", profileUrl: account.profile_url };
    }));
    if (conversation) return conversation;
    const path = decodeURIComponent(url.pathname);
    if (method === "POST" && ["/api/monitored-users/from-audit-result", "/api/monitored-users/comment-relation"].includes(path)) {
      const payload = JSON.parse(body);
      const context = payload.relation_context;
      const result = previewOutputs.find(item => item.id === (context?.parent_audit_result_id || payload.audit_result_id));
      if (!result) return json({ detail: "结果不存在" }, 404);
      const comment = context && result.comments?.find(item => item.comment_id === context.source_comment_id);
      if (context && !comment) return json({ detail: "评论不存在" }, 404);
      const id = `preview-publisher-${result.id}`;
      focusedPublishers.set(id, result);
      const taskTitle = previewJobs.find(job => job.id === result.job_id)?.display_name || "未命名任务";
      const title = payload.topic_title == null ? taskTopics.get(result.job_id!) || taskTitle : payload.topic_title.trim() || taskTitle;
      const folder = focusTopics.get(title) || { id: `preview-folder-${encodeURIComponent(title)}`, title, region: "", members: [] };
      if (!folder.members.includes(id)) folder.members.push(id);
      focusTopics.set(title, folder);
      taskTopics.set(result.job_id!, title);
      if (comment) {
        const relation = { id: `preview-relation-${comment.comment_id}`, monitored_user_id: id, platform: result.platform,
          display_name: comment.nickname, profile_url: comment.profile_url, source_comment_id: comment.comment_id, source_comment_text: comment.content,
          source_audit_result_id: result.id, analysis_job_id: "", analysis_status: "linked" };
        const existing = relations.get(id) || [];
        relations.set(id, [...existing.filter(item => item.id !== relation.id), relation]);
        return json({ relation, monitored_user_id: id, folder: { id: folder.id, title } });
      }
      return json({ item: focusAccount(id, result), folder: { id: folder.id, title } });
    }
    if (method !== "GET") return json({ detail: "模拟预览不执行真实任务操作。" }, 403);
    if (path === "/api/auth/config") return json({ enabled: true });
    if (path === "/api/auth/me") return json({ user: { id: "navigation-preview-user", username: "模拟预览 · 示例数据", role: "admin", status: "active", expires_at: null } });
    if (path === "/api/auth/csrf") return json({ csrf_token: "navigation-preview-only" });
    if (path === "/api/config") return json({ supported_platforms: ["dy", "xhs"], activity_stream_enabled: false, answer_stream_enabled: false, creation_answer_stream_enabled: false });
    if (path === "/api/historical-report-workspaces") return json({ items: [], has_more: false });
    if (path === "/api/crawler-accounts") return json({ items: [] });
    if (path === "/api/monitored-users") return json({ items: [...focusedPublishers].map(([id, result]) => focusAccount(id, result)) });
    if (path === "/api/monitored-user-folders") {
      const sourceJobId = url.searchParams.get("source_job_id") || "";
      const taskTitle = previewJobs.find(job => job.id === sourceJobId)?.display_name || "未命名任务";
      return json({ items: [...focusTopics.values()], task_title: taskTitle, default_title: taskTopics.get(sourceJobId) || taskTitle });
    }
    if (path === "/api/comment-risk-users") return json({ items: [] });
    if (path === "/api/task-settings") return json({ revision: 1, max_post_limit: 5, max_comment_limit: 10, parameters: { crawler_account_id: null, search_sort: "general", start_page: 1, max_notes: 5, max_total_notes: 5, max_comments: 10, collect_comments: true, get_sub_comment: false, collect_media: true, max_items_per_minute: 5, max_concurrency: 1, auto_analyze: true, analyze_limit: 5, analysis_batch_size: 1 } });
    if (path === "/api/me/task-quota") return json({ enabled: true, unlimited: true, legacy_record_count: 0, used: 0, limit: null, remaining: null, active_task: null });
    if (path === "/api/jobs") return json(previewJobs);
    const jobMatch = /^\/api\/jobs\/([^/]+)$/.exec(path);
    if (jobMatch) return json(previewJobs.find(job => job.id === jobMatch[1]) || {}, 200);
    if (path === "/api/audit-results") {
      if (url.searchParams.has("monitored_user_id")) {
        const result = focusedPublishers.get(url.searchParams.get("monitored_user_id")!);
        const items = result && getRiskLevel(result) !== "无风险" ? [result] : [];
        const summary = summarize(items);
        return json({ items, total: items.length, recent_count: items.length,
          high_risk_count: summary.high_count, medium_risk_count: summary.medium_count,
          pending_review_count: summary.review_count, latest_risk: items[0] || null, as_of: previewTime });
      }
      let items = previewOutputs.filter(item => !url.searchParams.get("job_id") || item.job_id === url.searchParams.get("job_id"));
      const level = url.searchParams.get("risk_level"), decision = url.searchParams.get("decision"), keyword = url.searchParams.get("keyword");
      const category = url.searchParams.get("result_category");
      const categoryLabels: Record<string, string> = { high: "高危", medium: "中危", review: "待复核", safe: "无风险" };
      if (category) items = items.filter(item => getRiskLevel(item) === categoryLabels[category]);
      if (level) items = items.filter(item => item.risk_level === level);
      if (decision) items = items.filter(item => item.decision === decision);
      if (keyword) items = items.filter(item => `${item.title} ${item.summary}`.toLowerCase().includes(keyword.toLowerCase()));
      if (url.searchParams.get("after_id")) items = items.filter(item => item.id! > Number(url.searchParams.get("after_id")));
      items = [...items].sort((a, b) => url.searchParams.get("sort") === "id" ? a.id! - b.id! : b.id! - a.id!);
      const total = items.length, offset = Number(url.searchParams.get("offset") || 0), limit = Number(url.searchParams.get("limit") || 1000);
      const page = items.slice(offset, offset + limit);
      return json({ items: page, total, next_after_id: page.length ? Math.max(...page.map(item => item.id!)) : Number(url.searchParams.get("after_id") || 0) });
    }
    const detail = /^\/api\/audit-results\/(\d+)$/.exec(path);
    if (detail) return json({ audit_result: previewOutputs.find(item => item.id === Number(detail[1])), evidence_groups: [] });
    return json({ detail: "此预览未连接真实服务。" }, 404);
  };
}
