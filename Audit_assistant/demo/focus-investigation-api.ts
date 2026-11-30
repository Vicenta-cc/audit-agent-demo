import type { InvestigationWorkspaceSession, InvestigationWorkspaceMessage, InvestigationWorkspaceState } from "../src/types/investigationCreation";
import type { InvestigationTurnResponse } from "../src/types/investigations";

import { safeDouyinProfileUrl } from "../src/services/focusUsers";
import { previewAccounts } from "./focus-preview-data";

interface PreviewWorkspace {
  workspace: InvestigationWorkspaceSession;
  messages: InvestigationWorkspaceMessage[];
}

const storageKey = "focus-preview:investigations:v1";
const sessions = new Map<string, PreviewWorkspace>();
try {
  const saved: PreviewWorkspace[] = JSON.parse(sessionStorage.getItem(storageKey) || "[]");
  for (const entry of saved) {
    if (entry.workspace?.workspace_session_id && Array.isArray(entry.messages)) {
      sessions.set(entry.workspace.workspace_session_id, entry);
    }
  }
} catch { /* Storage may be unavailable for local file previews. */ }

function persist() {
  try { sessionStorage.setItem(storageKey, JSON.stringify([...sessions.values()])); } catch { /* Keep this tab usable in memory. */ }
}

const json = (value: unknown, status = 200) => new Response(JSON.stringify(value), {
  status, headers: { "Content-Type": "application/json" }
});

function completedTurn(sessionId: string, reply: InvestigationWorkspaceMessage): InvestigationTurnResponse {
  return {
    session_id: sessionId, turn_id: reply.turn_id, status: "completed", stage: "completed",
    answer: reply.content, safe_message: "", retryable: false, updated_at: reply.created_at, event_sequence: 1
  };
}

function findTurn(id: string) {
  for (const [sessionId, session] of sessions) {
    const reply = session.messages.find(message => message.turn_id === id && message.role === "assistant");
    if (reply) return completedTurn(sessionId, reply);
  }
}

function postMessage(session: PreviewWorkspace, body: string) {
  let input: { content?: string; client_message_id?: string };
  try { input = JSON.parse(body); } catch { return json({ detail: "消息格式无效" }, 400); }
  const content = typeof input?.content === "string" ? input.content.trim() : "";
  const clientId = input?.client_message_id;
  if (!content || !clientId) return json({ detail: "需要消息内容和消息标识" }, 400);
  const existing = session.messages.find(message => message.message_id === clientId && message.role === "user");
  const turnId = existing?.turn_id || "preview-turn:" + crypto.randomUUID();
  const now = existing?.created_at || new Date().toISOString();
  if (!existing) {
    const target = content.match(/https:\/\/www\.douyin\.com\/user\/[A-Za-z0-9_-]+/)?.[0];
    const answer = target
      ? `本地演示已收到针对以下主页的调查要求：\n\n${target}\n\n正式环境会继续生成可供确认的调查方案。此次预览没有启动采集。`
      : "本地演示已收到这条调查要求。正式环境会继续生成可供确认的调查方案。此次预览没有启动采集。";
    session.messages.push(
      { role: "user", content, message_id: clientId, turn_id: turnId, created_at: now, sequence: session.messages.length + 1 },
      { role: "assistant", content: answer, message_id: "reply:" + turnId, turn_id: turnId, created_at: now, sequence: session.messages.length + 2 }
    );
    session.workspace.updated_at = now;
    persist();
  }
  return json({ session_id: session.workspace.workspace_session_id, turn_id: turnId, status: "running", updated_at: now }, 202);
}

export function handlePreviewInvestigation(url: URL, method: string, body: string, accounts: Array<{ id: string; name: string; profileUrl: string }> = previewAccounts): Response | undefined {
  const path = decodeURIComponent(url.pathname);
  if (path === "/api/investigation-workspaces") {
    if (method === "GET") {
      const items = [...sessions.values()].sort((a, b) => b.workspace.updated_at.localeCompare(a.workspace.updated_at)).map(session => ({
        workspace_session_id: session.workspace.workspace_session_id,
        title: session.messages[0]?.content.slice(0, 48) || "新调查需求",
        updated_at: session.workspace.updated_at, run_status: "", presentation_stage: ""
      }));
      const offset = Number(url.searchParams.get("offset")) || 0;
      const limit = Number(url.searchParams.get("limit")) || 50;
      return json({ items: items.slice(offset, offset + limit), has_more: offset + limit < items.length });
    }
    if (method === "POST") {
      const { monitored_user_id: targetId, profile_target: profileTarget } = JSON.parse(body || "{}");
      const account = accounts.find(item => item.id === targetId);
      if (targetId && !account) return json({ detail: "找不到该重点用户。" }, 404);
      if (account && !account.profileUrl) return json({ detail: "该重点用户缺少可用于调查的抖音主页。" }, 422);
      if (profileTarget && (targetId || !safeDouyinProfileUrl(profileTarget.profile_url))) return json({ detail: "主页目标无效。" }, 422);
      const key = "investigation-session:" + crypto.randomUUID();
      const now = new Date().toISOString();
      const workspace: InvestigationWorkspaceSession = {
        workspace_session_id: key, status: "active", created_at: now, updated_at: now,
        monitored_target: account ? { id: account.id, display_name: account.name, profile_url: account.profileUrl } : profileTarget ? { id: safeDouyinProfileUrl(profileTarget.profile_url), display_name: profileTarget.display_name, profile_url: safeDouyinProfileUrl(profileTarget.profile_url) } : null
      };
      sessions.set(key, { workspace, messages: [] });
      persist();
      return json(workspace, 201);
    }
  }
  const lookup = /^\/api\/investigation-workspaces\/([^/]+)(?:\/(messages|state|turns))?$/.exec(path);
  if (lookup) {
    const session = sessions.get(lookup[1]);
    if (!session) return json({ detail: "找不到该本地调查会话" }, 404);
    if (!lookup[2] && method === "GET") return json(session.workspace);
    if (lookup[2] === "messages" && method === "GET") return json(session.messages);
    if (lookup[2] === "turns" && method === "POST") return postMessage(session, body);
    if (lookup[2] === "state" && method === "GET") {
      const last = session.messages[session.messages.length - 1];
      const state: InvestigationWorkspaceState = { ...session,
        latest_turn: last ? completedTurn(lookup[1], last) : null, draft_artifact: null, run: null,
        activity_events: [], report_messages: [], latest_report_turn: null };
      return json(state);
    }
  }
  const status = /^\/api\/investigation-workspace-turns\/([^/]+)$/.exec(path);
  if (status && method === "GET") {
    const turn = findTurn(status[1]);
    return turn ? json(turn) : json({ detail: "找不到此轮本地调查消息" }, 404);
  }
}

// waitForTurn uses the browser's EventSource independently of fetch. Emit
// its regular terminal event locally so the preview stays entirely offline.
export function installPreviewInvestigationEvents() {
  class LocalEvents extends EventTarget {
    declare addEventListener: EventSource["addEventListener"];
    declare removeEventListener: EventSource["removeEventListener"];
    static readonly CONNECTING = 0;
    static readonly OPEN = 1;
    static readonly CLOSED = 2;
    readonly CONNECTING = 0;
    readonly OPEN = 1;
    readonly CLOSED = 2;
    readonly withCredentials = false;
    readonly url: string;
    readyState: number = this.OPEN;
    onopen = null;
    onerror = null;
    onmessage = null;

    constructor(value: string | URL) {
      super();
      this.url = String(value);
      const url = new URL(this.url);
      const route = /^\/api\/investigation-workspace-turns\/([^/]+)\/events$/.exec(decodeURIComponent(url.pathname));
      const turn = route && findTurn(route[1]);
      queueMicrotask(() => {
        if (this.readyState === this.CLOSED || !turn) return;
        this.dispatchEvent(new MessageEvent("turn", { data: JSON.stringify({
          ...turn, event_id: turn.turn_id + ":1", occurred_at: turn.updated_at, sequence: 1
        }) }));
      });
    }
    close() { this.readyState = this.CLOSED; }
  }
  window.EventSource = LocalEvents;
}
