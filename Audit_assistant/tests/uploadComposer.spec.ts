import { expect, test, type Page } from "@playwright/test";
const a = "investigation-session:upload-a", b = "investigation-session:upload-b";
const now = "2026-12-04T10:00:00Z";
const image = { name: "材料.png", mimeType: "image/png", buffer: Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=", "base64") };
const video = { name: "材料.mp4", mimeType: "video/mp4", buffer: Buffer.from("mp4") };
async function setup(page: Page, options: { failUpload?: boolean; failSend?: boolean; history?: boolean; holdUploads?: boolean; holdSends?: boolean } = {}) {
  const uploads: string[] = [], turns: any[] = [], release: Array<() => void> = [], releaseSend: Array<() => void> = [];
  await page.addInitScript(() => { Object.defineProperty(window, "EventSource", { value: class extends EventTarget { close() {} } }); });
  await page.route("**/api/**", async route => {
    const req = route.request(), path = decodeURIComponent(new URL(req.url()).pathname);
    if (path === "/api/auth/config" || path === "/api/me/task-quota") return route.fulfill({ json: { enabled: false } });
    if (path === "/api/investigation-workspaces") return route.fulfill({ json: { items: [a, b].map((id, i) => ({ workspace_session_id: id, title: i ? "会话B" : "会话A", updated_at: now, run_status: "", presentation_stage: "" })), has_more: false } });
    if (path.endsWith("/state")) return route.fulfill({ json: {
      workspace: { workspace_session_id: path.split("/").at(-2), status: "active", created_at: now, updated_at: now },
      messages: options.history ? [{ message_id: "old-message", role: "user", content: path.includes(encodeURIComponent(b)) || path.includes(b) ? "会话B" : "会话A", created_at: now, attachments: [{ id: "old-file", filename: "旧图片.png", media_type: "image", content_type: "image/png", size: 3, sha256: "hash", status: "ready", created_at: now }] }] : [],
      latest_turn: null, draft_artifact: null, run: null, report_messages: [], latest_report_turn: null, activity_events: []
    } });
    if (path.endsWith("/attachments") && req.method() === "POST") {
      uploads.push(req.headers()["idempotency-key"]);
      if (options.holdUploads) await new Promise<void>(resolve => release.push(resolve));
      if (options.failUpload && uploads.length === 1) return route.fulfill({ status: 503, json: { detail: "暂时无法上传" } });
      const isVideo = req.postDataBuffer()?.includes(Buffer.from("材料.mp4"));
      return route.fulfill({ json: { attachment: { id: `asset-${uploads.length}`, filename: isVideo ? video.name : image.name, media_type: isVideo ? "video" : "image", content_type: isVideo ? video.mimeType : image.mimeType, size: 3, sha256: "hash", status: "ready", created_at: now } } });
    }
    if (path.endsWith("/turns") && req.method() === "POST") {
      turns.push(req.postDataJSON());
      const sendIndex = turns.length;
      if (options.holdSends) await new Promise<void>(resolve => releaseSend.push(resolve));
      if (options.failSend && sendIndex === 1) return route.fulfill({ status: 503, json: { detail: "暂时无法发送" } });
      return route.fulfill({ json: { turn_id: "turn-upload", status: "accepted", updated_at: now } });
    }
    if (path.includes("/investigation-workspace-turns/")) return route.fulfill({ json: { turn_id: "turn-upload", status: "running" } });
    if (path.includes("/attachments/")) return route.fulfill({ contentType: "image/png", body: image.buffer });
    return route.fulfill({ json: { items: [] } });
  });
  await page.goto(`/investigation/${encodeURIComponent(a)}`);
  await expect(page.getByRole("button", { name: "添加图片或视频" })).toBeVisible();
  return { uploads, turns, release, releaseSend };
}
async function draggedFiles(page: Page, files = [image, video]) {
  return page.evaluateHandle(files => {
    const transfer = new DataTransfer();
    for (const file of files) transfer.items.add(new File([new Uint8Array(file.bytes)], file.name, { type: file.mimeType }));
    return transfer;
  }, files.map(file => ({ name: file.name, mimeType: file.mimeType, bytes: Array.from(file.buffer) })));
}

test("dragging a mixed batch over nested input controls adds once and waits for explicit send", async ({ page }) => {
  const { uploads, turns } = await setup(page);
  const dataTransfer = await draggedFiles(page);
  const composer = page.locator(".inv-center-area");
  await composer.dispatchEvent("dragenter", { dataTransfer });
  await expect(page.getByText("松开即可添加图片或视频", { exact: true })).toBeVisible();
  await page.screenshot({ path: "/tmp/upload-chat-drop-active.png" });
  await page.locator("textarea").dispatchEvent("dragenter", { dataTransfer });
  await composer.dispatchEvent("dragleave", { dataTransfer });
  await expect(composer).toHaveClass(/is-dragging-files/);
  await page.locator("textarea").dispatchEvent("dragover", { dataTransfer });
  await page.locator(".inv-timeline-inner").dispatchEvent("drop", { dataTransfer });
  await expect(composer).not.toHaveClass(/is-dragging-files/);
  await expect(page.getByText("上传完成", { exact: true })).toHaveCount(2);
  expect(uploads).toHaveLength(2);
  expect(turns).toHaveLength(0);
  await page.getByRole("button", { name: "发送消息", exact: true }).click();
  await expect.poll(() => turns.length).toBe(1);
  expect(turns[0].attachment_ids).toHaveLength(2);
  await dataTransfer.dispose();
});

test("dropped unsupported and oversized files reuse validation without uploading", async ({ page }) => {
  const { uploads } = await setup(page);
  const dataTransfer = await page.evaluateHandle(() => {
    const transfer = new DataTransfer();
    for (const [name, size] of [["不支持.txt", 5], ["大图片.png", 50 * 1024 * 1024 + 1], ["大视频.mp4", 1024 * 1024 * 1024 + 1]] as const) {
      const file = new File(["test"], name);
      Object.defineProperty(file, "size", { value: size });
      transfer.items.add(file);
    }
    return transfer;
  });
  await page.locator(".inv-upload-hint").dispatchEvent("drop", { dataTransfer });
  const pending = page.getByLabel("待发送附件");
  await expect(pending).toContainText("请选择 JPEG、PNG、WebP 图片或 MP4、MOV 视频");
  await expect(pending).toContainText("图片不能超过 50 MiB");
  await expect(pending).toContainText("视频不能超过 1 GiB");
  expect(uploads).toHaveLength(0);
  await expect(page.getByRole("button", { name: "发送消息", exact: true })).toBeDisabled();
  await dataTransfer.dispose();
});

test("leaving the chat area clears the highlight and text drags stay untouched", async ({ page }) => {
  const { uploads } = await setup(page);
  const composer = page.locator(".inv-center-area");
  const dataTransfer = await draggedFiles(page);
  await composer.dispatchEvent("dragenter", { dataTransfer });
  await expect(composer).toHaveClass(/is-dragging-files/);
  await composer.dispatchEvent("dragleave", { dataTransfer });
  await expect(composer).not.toHaveClass(/is-dragging-files/);
  const notCancelled = await composer.evaluate(element => {
    const transfer = new DataTransfer();
    transfer.setData("text/plain", "保留文字拖拽");
    return ["dragenter", "dragover", "drop"].map(type => element.dispatchEvent(new DragEvent(type, { bubbles: true, cancelable: true, dataTransfer: transfer })));
  });
  expect(notCancelled).toEqual([true, true, true]);
  await expect(composer).not.toHaveClass(/is-dragging-files/);
  expect(uploads).toHaveLength(0);
  await dataTransfer.dispose();
});

test("sidebar does not upload and switching sessions resets drag feedback", async ({ page }) => {
  const { uploads } = await setup(page);
  const transfer = await draggedFiles(page);
  const sidebar = page.getByRole("complementary", { name: "调查会话侧边栏" });
  await sidebar.dispatchEvent("drop", { dataTransfer: transfer });
  expect(uploads).toHaveLength(0);
  const chat = page.locator(".inv-center-area");
  await chat.dispatchEvent("dragenter", { dataTransfer: transfer });
  await expect(chat).toHaveClass(/is-dragging-files/);
  await sidebar.getByText("会话B", { exact: true }).click();
  await expect(chat).not.toHaveClass(/is-dragging-files/);
  await transfer.dispose();
});

test("sending blocks file drops and prevents browser default handling", async ({ page }) => {
  const { uploads, turns, releaseSend } = await setup(page, { holdSends: true });
  await page.locator("textarea").fill("处理中");
  await page.getByRole("button", { name: "发送消息", exact: true }).click();
  await expect.poll(() => turns.length).toBe(1);
  const dataTransfer = await draggedFiles(page);
  const composer = page.locator(".inv-center-area");
  await composer.dispatchEvent("dragenter", { dataTransfer });
  await expect(composer).not.toHaveClass(/is-dragging-files/);
  const cancelled = await composer.evaluate((element, transfer) => !element.dispatchEvent(new DragEvent("drop", { bubbles: true, cancelable: true, dataTransfer: transfer })), dataTransfer);
  expect(cancelled).toBe(true);
  await expect(page.getByLabel("待发送附件")).toHaveCount(0);
  expect(uploads).toHaveLength(0);
  releaseSend.forEach(resolve => resolve());
  await dataTransfer.dispose();
});

for (const content of ["", "分析图片与视频"]) test(`mixed batch sends only with explicit send: ${content || "attachment-only"}`, async ({ page }) => {
  const { uploads, turns } = await setup(page);
  await page.getByLabel("选择图片或视频").setInputFiles([image, video]);
  await expect(page.getByText("上传完成", { exact: true })).toHaveCount(2);
  if (!content) await page.screenshot({ path: "/tmp/upload-composer-ready.png" });
  expect(uploads).toHaveLength(2); expect(turns).toHaveLength(0);
  if (content) await page.locator("textarea").fill(content);
  await page.getByRole("button", { name: "发送消息", exact: true }).dblclick();
  await expect.poll(() => turns.length).toBe(1);
  expect(turns[0].attachment_ids).toHaveLength(2); expect(turns[0].content).toBe(content);
  await expect(page.getByLabel("待发送附件")).toHaveCount(0);
  await expect(page.locator(".inv-message-attachment")).toHaveCount(2);
  if (!content) await page.screenshot({ path: "/tmp/upload-composer-sent.png" });
});
test("failed upload blocks send, retry keeps key and removal unblocks", async ({ page }) => {
  const { uploads, turns } = await setup(page, { failUpload: true });
  await page.getByLabel("选择图片或视频").setInputFiles(image);
  await expect(page.getByRole("button", { name: "重试", exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "发送消息", exact: true })).toBeDisabled();
  await page.getByRole("button", { name: "重试", exact: true }).click();
  await expect(page.getByText("上传完成", { exact: true })).toBeVisible();
  expect(uploads[0]).toBe(uploads[1]); expect(turns).toHaveLength(0);
  await page.getByRole("button", { name: `移除 ${image.name}`, exact: true }).click();
  await expect(page.getByLabel("待发送附件")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "发送消息", exact: true })).toBeDisabled();
});
test("send rejection preserves payload and reuses client message id without duplicate bubble", async ({ page }) => {
  const { turns } = await setup(page, { failSend: true });
  await page.getByLabel("选择图片或视频").setInputFiles(image);
  await expect(page.getByText("上传完成", { exact: true })).toBeVisible();
  await page.locator("textarea").fill("保留文字和附件");
  await page.getByRole("button", { name: "发送消息", exact: true }).click();
  await expect(page.getByRole("button", { name: "发送消息", exact: true })).toBeEnabled();
  await expect(page.locator("textarea")).toHaveValue("保留文字和附件");
  await expect(page.getByLabel("待发送附件")).toBeVisible();
  await page.getByRole("button", { name: "发送消息", exact: true }).click();
  await expect.poll(() => turns.length).toBe(2);
  expect(turns[0]).toEqual(turns[1]);
  await expect(page.locator(".inv-msg-user")).toHaveCount(1);
  await expect(page.locator("textarea")).toHaveValue("");
});
test("pending files remain in their session and durable history renders after refresh", async ({ page }) => {
  await setup(page, { history: true });
  await expect(page.locator(".inv-message-attachment a")).toHaveText("旧图片.png");
  await page.getByLabel("选择图片或视频").setInputFiles(image);
  await expect(page.getByText("上传完成", { exact: true })).toBeVisible();
  const sidebar = page.getByRole("complementary", { name: "调查会话侧边栏" });
  await sidebar.getByText("会话B", { exact: true }).click();
  await expect(page.getByLabel("待发送附件")).toHaveCount(0);
  await sidebar.getByText("会话A", { exact: true }).click();
  await expect(page.getByLabel("待发送附件")).toContainText(image.name);
  await page.reload();
  await expect(page.getByLabel("待发送附件")).toHaveCount(0);
  await expect(page.locator(".inv-message-attachment a")).toHaveText("旧图片.png");
});

test("batch has two concurrent uploads, queued files block send and can be removed", async ({ page }) => {
  const { uploads, release, turns } = await setup(page, { holdUploads: true });
  await page.getByLabel("选择图片或视频").setInputFiles([image, video, { ...image, name: "第三张.png" }]);
  await expect(page.getByText("正在上传", { exact: true })).toHaveCount(2);
  await expect(page.getByText("等待上传", { exact: true })).toHaveCount(1);
  expect(uploads).toHaveLength(2);
  await expect(page.getByRole("button", { name: "发送消息", exact: true })).toBeDisabled();
  await page.getByRole("button", { name: "移除 第三张.png", exact: true }).click();
  release.forEach(resolve => resolve());
  await expect(page.getByText("上传完成", { exact: true })).toHaveCount(2);
  expect(uploads).toHaveLength(2); expect(turns).toHaveLength(0);
});
test("removing an in-flight upload aborts it and ignores late completion", async ({ page }) => {
  const { uploads, release } = await setup(page, { holdUploads: true });
  await page.getByLabel("选择图片或视频").setInputFiles([image, video, { ...image, name: "第三张.png" }]);
  await expect(page.getByText("正在上传", { exact: true })).toHaveCount(2);
  await page.getByRole("button", { name: `移除 ${image.name}`, exact: true }).click();
  await expect.poll(() => uploads.length).toBe(3);
  release.forEach(resolve => resolve());
  await expect(page.getByText("上传完成", { exact: true })).toHaveCount(2);
  await expect(page.getByLabel("待发送附件")).not.toContainText(image.name);
});
test("owner change clears queued files and ignores old upload completion", async ({ page }) => {
  const { release } = await setup(page, { holdUploads: true });
  await page.evaluate(async () => {
    const load = (path: string) => import(path);
    const React = (await load("/node_modules/.vite/deps/react.js")).default;
    const { useUploadComposer } = await load("/src/features/investigation/useUploadComposer.ts");
    const { mountPresentation } = await load("/tests/presentationMount.tsx");
    function Harness() {
      const [owner, setOwner] = React.useState("first");
      const uploads = useUploadComposer(owner);
      return React.createElement("div", null,
        React.createElement("button", { onClick: () => uploads.add("owner-session", [new File(["image"], "private.png", { type: "image/png" })]) }, "添加私有附件"),
        React.createElement("button", { onClick: () => setOwner("second") }, "切换身份"),
        React.createElement("output", null, uploads.items.map((item: any) => item.file.name + ":" + item.status).join(" ")));
    }
    const host = document.createElement("div"); document.body.replaceChildren(host);
    mountPresentation(host, React.createElement(Harness));
  });
  await page.getByRole("button", { name: "添加私有附件" }).click();
  await expect(page.locator("output")).toContainText("uploading");
  await page.getByRole("button", { name: "切换身份" }).click();
  await expect(page.locator("output")).toHaveText("");
  release.forEach(resolve => resolve());
  await expect(page.locator("output")).toHaveText("");
});
test("31 long filenames fit a scrollable attachment area on narrow screens", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await setup(page);
  await page.getByLabel("选择图片或视频").setInputFiles(Array.from({ length: 31 }, (_, index) => ({ ...image, name: `这是较长的材料文件名称用于检查窄屏布局-${index}.png` })));
  await expect(page.getByText("上传完成", { exact: true })).toHaveCount(31);
  const sizes = await page.evaluate(() => {
    const list = document.querySelector('[aria-label="待发送附件"]')!;
    const input = document.querySelector(".inv-input-box-container")!;
    return { listHeight: list.clientHeight, scrollHeight: list.scrollHeight, inputWidth: input.getBoundingClientRect().width, inputTop: input.getBoundingClientRect().top, listBottom: list.getBoundingClientRect().bottom, overflow: document.documentElement.scrollWidth > window.innerWidth };
  });
  expect(sizes.listHeight).toBeLessThanOrEqual(104);
  expect(sizes.scrollHeight).toBeGreaterThan(sizes.listHeight);
  expect(sizes.inputWidth).toBeGreaterThan(300);
  expect(sizes.inputTop).toBeGreaterThanOrEqual(sizes.listBottom);
  expect(sizes.overflow).toBe(false);
  await page.screenshot({ path: "/tmp/upload-composer-narrow.png" });
});

import type { TaskDraft } from '../src/types/investigation';
import type { ConfirmationPreview, InvestigationDraftArtifact, InvestigationWorkspaceState, UploadManifest } from '../src/types/investigationCreation';
const manifest = (prefix: string, count = 31): UploadManifest => ({ schema_version: 'upload-manifest-v1', session_id: 'workspace', assets: Array.from({ length: count }, (_, index) => ({ id: `${prefix}-${index}`, filename: `${prefix}-${index}.${index % 2 ? 'mp4' : 'png'}`, media_type: index % 2 ? 'video' : 'image', content_type: index % 2 ? 'video/mp4' : 'image/png', size: 200, sha256: 'a'.repeat(64) })) });
const upload = manifest('current');
const draft: TaskDraft = { taskName: '素材审核', taskType: '上传素材审核', subject: '识别违规宣传', mode: 'upload', platforms: [], keywords: [], matchedRuleSet: '审核规则', ruleSetDescription: '', status: '等待确认', confirmed: false, uploadManifest: upload };
const preview: ConfirmationPreview = { draft_id: 'draft', draft_revision: 2, title: draft.taskName, objective: draft.subject, mode: 'upload', platform: 'local', upload_manifest: upload, resolved_search_terms: [], creator_url: '', recall_plan: { strategy: 'none', lexicon_id: '', lexicon_title: '', enabled_main_term_count: 0, enabled_main_terms: [], temporary_terms: [], source_lexicon_ids: [] }, ruleset_revision: { id: 'rule-v1', ruleset_id: 'rule', name: '审核规则', domain: 'risk', version: 1, enabled_rule_count: 1, content_hash: 'hash' }, max_notes: 10, max_posts_per_keyword: 30, max_comments_per_post: 20, can_confirm: true, blockers: [] };
const artifact = (files: UploadManifest, revision: number): InvestigationDraftArtifact => ({ artifact_type: 'investigation_draft', presentation_stage: 'confirmation', draft_id: 'draft', draft_revision: revision, draft: { id: 'draft', current_revision: revision, status: 'DRAFT', title: draft.taskName, objective: draft.subject, created_at: '', updated_at: '', confirmed_revision: null, confirmed_at: '', configuration: { schema_version: 'investigation-draft-config-v4', platform: 'local', investigation: { mode: 'upload', upload_manifest: files }, judgement: { strategy: 'existing_ruleset', ruleset_revision_id: 'rule-v1', expected_ruleset_version: 1, expected_ruleset_content_hash: 'hash' } } }, confirmation_preview: { ...preview, draft_revision: revision, upload_manifest: files }, suggestion: null });

test("confirmation reloads changed upload revision before a second explicit click", async ({ page }) => {
  let changed = false;
  const confirmations: any[] = [];
  const older = artifact(manifest("visible", 1), 1), newer = artifact(manifest("changed", 2), 2);
  await page.route("**/api/**", async route => {
    const path = decodeURIComponent(new URL(route.request().url()).pathname);
    if (path === "/api/auth/config" || path === "/api/me/task-quota") return route.fulfill({ json: { enabled: false } });
    if (path === "/api/investigation-workspaces") return route.fulfill({ json: { items: [{ workspace_session_id: a, title: "版本竞态", updated_at: now }], has_more: false } });
    if (path.endsWith("/state")) {
      const current = changed ? newer : older;
      return route.fulfill({ json: { workspace: { workspace_session_id: a, status: "active", created_at: now, updated_at: now }, draft_artifact: current, run: null, latest_turn: null, report_messages: [], activity_events: [], messages: [{ message_id: `proposal-${current.draft_revision}`, role: "assistant", content: "请核对材料", artifact: current, created_at: now }] } });
    }
    if (path.endsWith("/confirmation-preview")) return route.fulfill({ json: newer.confirmation_preview });
    if (path.endsWith("/investigation-drafts/draft")) { changed = true; return route.fulfill({ json: newer.draft }); }
    if (path.endsWith("/confirm-and-queue") || path.includes("/investigation-runs/")) {
      if (route.request().method() === "POST") confirmations.push(route.request().postDataJSON());
      return route.fulfill({ json: { created_at: now, updated_at: now, report_status: "pending", run_id: "confirmed-upload", draft_id: "draft", draft_revision: 2, status: "QUEUED", job_id: "job", task_stats: {}, audit_results: [], logs: [], crawl_status: "pending", analysis_status: "pending" } });
    }
    return route.fulfill({ json: { items: [] } });
  });
  await page.goto(`/investigation/${encodeURIComponent(a)}`);
  await page.getByLabel("最终任务确认卡").getByRole("button", { name: "查看文件清单", exact: true }).click();
  await expect(page.getByText(/visible-0.png/)).toBeVisible();
  await page.getByRole("button", { name: "确认并开始调查", exact: true }).click();
  await expect(page.getByLabel("最终任务确认卡")).toContainText(/2\s*个文件/);
  const expand = page.getByLabel("最终任务确认卡").getByRole("button", { name: "查看文件清单", exact: true });
  if (await expand.isVisible()) await expand.click();
  await expect(page.getByText(/changed-1.mp4/)).toBeVisible();
  await expect(page.getByText("配置刚刚发生变化，已载入最新内容，请重新核对。", { exact: true })).toBeVisible();
  expect(confirmations).toHaveLength(0);
  await page.getByRole("button", { name: "确认并开始调查", exact: true }).click();
  await expect.poll(() => confirmations.length).toBe(1);
  expect(confirmations[0].expected_revision).toBe(2);
  await expect(page.getByRole("button", { name: "确认并开始调查", exact: true })).toHaveCount(0);
  await expect(page.getByText("任务配置已确认", { exact: false })).toBeVisible();
});

for (const failSend of [false, true]) test(`deleting a pending sender permits B and ignores late A (${failSend})`, async ({ page }) => {
  const { turns, releaseSend } = await setup(page, { holdSends: true, failSend });
  await page.locator("textarea").fill("A请求");
  await page.getByRole("button", { name: "发送消息", exact: true }).click();
  await expect.poll(() => turns.length).toBe(1);
  await page.locator(".inv-session-item.is-active").getByRole("button", { name: "更多操作" }).click();
  await page.getByText("删除会话", { exact: true }).click();
  await page.getByRole("button", { name: "永久删除", exact: true }).click();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(page).toHaveURL(new RegExp(encodeURIComponent(b)));
  await page.locator("textarea").fill("B请求");
  await expect(page.getByRole("button", { name: "发送消息", exact: true })).toBeEnabled();
  await page.getByRole("button", { name: "发送消息", exact: true }).click();
  await expect.poll(() => turns.length).toBe(2);
  releaseSend[0]();
  await expect(page.locator("textarea")).toBeDisabled();
  await expect(page.getByRole("button", { name: "发送消息", exact: true })).toBeDisabled();
  releaseSend[1]();
});

test("recovery marks only the frozen revision confirmed", async () => {
  const { restoreInvestigationWorkspace } = await import("../src/features/investigation/workspaceRecovery");
  const old = artifact(manifest("old", 1), 1), current = artifact(manifest("new", 2), 2);
  const state = { workspace: { workspace_session_id: a, status: "active", created_at: now, updated_at: now }, draft_artifact: current, run: { run_id: "frozen", draft_id: "draft", draft_revision: 2, status: "QUEUED", created_at: now, updated_at: now, audit_results: [], task_stats: {} }, messages: [old, current].map(item => ({ message_id: `revision-${item.draft_revision}`, role: "assistant", content: "", artifact: item, created_at: now })) } as unknown as InvestigationWorkspaceState;
  const restored = restoreInvestigationWorkspace(state);
  expect(restored.messages.find(item => item.id === "revision-1")?.draftData?.confirmed).toBe(false);
  expect(restored.messages.find(item => item.id === "revision-2")?.draftData?.confirmed).toBe(true);
});


test("existing platform history retains the original earlier-revision snapshot", async () => {
  const { restoreInvestigationWorkspace } = await import("../src/features/investigation/workspaceRecovery");
  const platformArtifact = (revision: number) => {
    const value = artifact(manifest("unused", 1), revision);
    value.confirmation_preview = { ...value.confirmation_preview, mode: "search", platform: "dy", resolved_search_terms: [`revision-${revision}`], upload_manifest: undefined };
    value.draft.configuration = { ...value.draft.configuration, platform: "dy", investigation: { mode: "search", recall_plan: { strategy: "temporary_terms", terms: [`revision-${revision}`], source_lexicon_ids: [] } } };
    return value;
  };
  const old = platformArtifact(1), current = platformArtifact(2);
  const state = { workspace: { workspace_session_id: a, status: "active", created_at: now, updated_at: now }, draft_artifact: current, run: { run_id: "frozen", draft_id: "draft", draft_revision: 2, status: "QUEUED", created_at: now, updated_at: now, audit_results: [], task_stats: {} }, messages: [old, current].map(item => ({ message_id: `platform-${item.draft_revision}`, role: "assistant", content: "", artifact: item, created_at: now })) } as unknown as InvestigationWorkspaceState;
  const restored = restoreInvestigationWorkspace(state);
  const oldMessage = restored.messages.find(item => item.id === "platform-1")!;
  expect(oldMessage.draftData?.keywords).toEqual(["revision-1"]);
  expect(oldMessage.confirmationPreview?.draft_revision).toBe(1);
  expect(oldMessage.draftData?.confirmed).toBe(true);
});
