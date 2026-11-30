import { createRoot } from "react-dom/client";
import { MemoryRouter } from "react-router-dom";
import { AppRouter } from "../src/app/router";
import { TopNavigation } from "../src/components/navigation/TopNavigation";
import { AuthBoundary } from "../src/features/auth/AuthBoundary";
import { RuleAssistantWorkspaceProvider } from "../src/features/rule-assistant/RuleAssistantWorkspaceContext";
import { getFocusFolders, getLinkDraft, savePreviewLink, previewJobTitle, linkSource } from "./focus-link-store";
import { handlePreviewInvestigation, installPreviewInvestigationEvents } from "./focus-investigation-api";
import { previewAuditDetail } from "./focus-preview-data";
import "../src/styles/tokens.css";
import "../src/styles/global.css";
import "../src/styles/focus-users.css";
import "../src/styles/monitor-tasks.css";
import "../src/styles/create-task.css";
import "../src/styles/risk-workbench.css";
import "../src/styles/task-outputs.css";
import "../src/styles/config-center.css";
import "../src/styles/crawler-accounts.css";
import "../src/styles/conversational-create.css";
import "../src/styles/investigation-workspace.css";
import "../src/styles/rule-assistant.css";

const json = (value: unknown, status = 200) => new Response(JSON.stringify(value), {
  status, headers: { "Content-Type": "application/json" }
});

// Standalone file previews have an opaque origin. Every read is served from
// memory, including investigation drafts and conversation turns.
window.XHS_AUDIT_API_BASE = "https://preview.invalid";
installPreviewInvestigationEvents();
window.fetch = async (input, options) => {
  const request = input instanceof Request ? input : null;
  const url = new URL(request?.url ?? String(input), window.XHS_AUDIT_API_BASE);
  const path = url.pathname;
  const method = (options?.method ?? request?.method ?? "GET").toUpperCase();
  const body = typeof options?.body === "string" ? options.body : request ? await request.text() : "";
  const conversation = handlePreviewInvestigation(url, method, body);
  if (conversation) return conversation;
  if (path === "/api/monitored-user-folders" && method === "GET") {
    const task = url.searchParams.get("source_job_id") || "";
    const sample = task === linkSource.jobId ? getLinkDraft({ source: "comment_user_analysis", source_job_id: task,
      parent_audit_result_id: linkSource.resultId, source_comment_id: linkSource.comments[0].comment_id }) : null;
    return json({ items: getFocusFolders(), task_title: previewJobTitle(task) || "", default_title: sample?.defaultTitle || "" });
  }
  if (path === "/api/monitored-users/comment-relation" && method === "POST") {
    try {
      const data = JSON.parse(body);
      const draft = getLinkDraft(data.relation_context);
      const folder = savePreviewLink(draft, data.topic_title);
      return json({ relation: { monitored_user_id: draft.accountId }, monitored_user_id: draft.accountId, folder });
    } catch (error) { return json({ detail: error instanceof Error ? error.message : "无法保存示例关联" }, 400); }
  }
  if (method !== "GET") {
    return json({ detail: "本地预览仅提供示例数据" }, 403);
  }
  switch (path) {
    case "/api/auth/config": return json({ enabled: true });
    case "/api/auth/me": return json({ user: { id: "demo-admin", username: "演示管理员", role: "admin", status: "active" } });
    case "/api/auth/csrf": return json({ csrf_token: "preview-only" });
    case "/api/me/task-quota": return json({ enabled: true, unlimited: true, legacy_record_count: 0, used: 0, limit: null, remaining: null, active_task: null });
    case "/api/historical-report-workspaces": return json({ items: [], has_more: false });
  }
  const job = /^\/api\/jobs\/([^/]+)$/.exec(path);
  const title = job && previewJobTitle(job[1]);
  if (job && title) return json({ id: job[1], display_name: title, platform: "dy", status: "completed" });
  const detail = /^\/api\/audit-results\/(\d+)$/.exec(path);
  if (detail) {
    const result = previewAuditDetail(detail[1]);
    if (result) return json(result);
  }
  return json({ detail: "此页面未提供离线示例数据" }, 404);
};

createRoot(document.getElementById("root")!).render(
  <MemoryRouter initialEntries={[window.location.hash === "#comments" ? "/tasks/demo-job-scenic/outputs/61001#comments" : "/users"]}>
    <AuthBoundary>
      <RuleAssistantWorkspaceProvider>
        <TopNavigation />
        <AppRouter />
      </RuleAssistantWorkspaceProvider>
    </AuthBoundary>
  </MemoryRouter>
);
