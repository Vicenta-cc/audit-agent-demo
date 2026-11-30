import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { build } from "vite";
const bundle = await build({ configFile: false, envDir: false, publicDir: false, logLevel: "error", build: { write: false, minify: false, lib: { entry: fileURLToPath(new URL("./navigation-preview-data.ts", import.meta.url)), formats: ["es"], fileName: "fixture" } } });
const fixtureCode = (Array.isArray(bundle) ? bundle[0] : bundle).output.find(item => item.type === "chunk").code;
const fixture = await import(`data:text/javascript;base64,${Buffer.from(fixtureCode).toString("base64")}`);
const removedCacheKeys = [];
globalThis.window = { sessionStorage: { removeItem: key => removedCacheKeys.push(key) } };
fixture.installPreviewApi();
assert.deepEqual(removedCacheKeys, ["saasv2:monitor-tasks:snapshot:v1", "saasv2:monitor-tasks:snapshot:v2", "saasv2:monitor-tasks:snapshot:v3"]);
const quota = await (await window.fetch("https://preview.invalid/api/me/task-quota")).json();
assert.equal(quota.unlimited, true);
assert.equal(quota.active_task, null);
const auth = await (await window.fetch("https://preview.invalid/api/auth/me")).json();
assert.equal(auth.user.id, "navigation-preview-user");
const activeWorkspace = await fixture.seedPreviewInvestigations();
assert.match(activeWorkspace, /^investigation-session:/);
assert.equal(await fixture.seedPreviewInvestigations(), activeWorkspace);
const workspaces = await (await window.fetch("https://preview.invalid/api/investigation-workspaces")).json();
assert.equal(workspaces.items.length, 2);
const restored = await (await window.fetch(`https://preview.invalid/api/investigation-workspaces/${encodeURIComponent(activeWorkspace)}/state`)).json();
assert.equal(restored.messages.length, 2);
assert.match(restored.messages[0].content, /城市文旅内容专项调查/);
const followup = await window.fetch(`https://preview.invalid/api/investigation-workspaces/${encodeURIComponent(activeWorkspace)}/turns`, { method: "POST", body: JSON.stringify({ content: "继续核对这项调查", client_message_id: "preview-test-followup" }) });
assert.equal(followup.status, 202);
const followed = await (await window.fetch(`https://preview.invalid/api/investigation-workspaces/${encodeURIComponent(activeWorkspace)}/state`)).json();
assert.equal(followed.messages.length, 4);
const request = async query => (await window.fetch(`https://preview.invalid/api/audit-results?${query}`)).json();
assert.equal(fixture.previewOutputs.length, 1408);
for (const job of fixture.previewJobs) {
  const stats = job.task_stats;
  assert.equal(stats.ingested_count, stats.completed_analysis_count + (stats.queued_analysis_count || 0) + (stats.analyzing_count || 0) + stats.failed_analysis_count);
  if (stats.pending_analysis_count !== undefined) assert.equal(stats.pending_analysis_count, (stats.queued_analysis_count || 0) + stats.failed_analysis_count);
}
assert.equal(fixture.previewJobs[2].task_stats.queued_analysis_count, 12);
assert.equal(new Set(fixture.previewOutputs.map(item => item.id)).size, 1408);
assert.deepEqual(fixture.previewJobs[0].risk_summary, { status: "risk", risk_count: 55, review_count: 25, high_count: 18, medium_count: 37, low_count: 0 });
const latest = await request("job_id=demo-completed&limit=1&sort=latest");
assert.equal(latest.total, 1280);
assert.equal(latest.items.length, 1);
const first = await request("job_id=demo-completed&limit=1000&sort=id&after_id=0");
assert.equal(first.items.length, 1000);
const next = await request(`job_id=demo-completed&limit=1000&sort=id&after_id=${first.items.at(-1).id}`);
assert.equal(next.items.length, 280);
assert.equal(next.items.at(-1).id, latest.items[0].id);
assert.equal(next.next_after_id, Math.max(...next.items.map(item => item.id)));
assert.equal(latest.next_after_id, latest.items[0].id);
const recent = await request("limit=100&sort=latest");
assert.equal(recent.items.length, 100);
assert.equal(recent.total, 1408);
const secondPage = await request("limit=20&offset=20&sort=latest");
assert.equal(secondPage.items.length, 20);
assert.equal(secondPage.total, 1408);
const high = await request("risk_level=high&limit=1");
assert.equal(high.total, 23);
const medium = await request("risk_level=medium&limit=1");
assert.equal(medium.total, 46);
const review = await request("risk_level=low&limit=1");
assert.equal(review.total, 34);
const safe = await request("decision=pass&limit=1");
assert.equal(safe.total, 1305);
assert.equal(high.total + medium.total + review.total + safe.total, 1408);
for (const [category, total] of [["high", 23], ["medium", 46], ["review", 34], ["safe", 1305]]) {
  const page = await request(`result_category=${category}&limit=1`);
  assert.equal(page.total, total);
  assert.equal(page.items.length, 1);
}
const withAliases = { ...fixture.previewOutputs[0], id: 90000, risk_level: " 高风险 ", decision: "reject" };
fixture.previewOutputs.push(withAliases);
assert.equal((await request("result_category=high&limit=1")).total, 24);
fixture.previewOutputs.pop();
const denied = await window.fetch("https://preview.invalid/api/jobs/demo-running/pause", { method: "POST" });
assert.equal(denied.status, 403);
const html = await readFile(new URL("./navigation-preview.html", import.meta.url), "utf8");
assert.match(html, /connect-src 'none'/);
assert.doesNotMatch(html, /<script[^>]+src=/);
console.log("PASS: real workspace fixture restoration/followup, auth, totals, full pagination, risk filters, blocked job mutations, standalone CSP");

fixture.installPreviewApi({ failWorkspaceCreationOnce: true });
const failedCreate = await window.fetch("https://preview.invalid/api/investigation-workspaces", { method: "POST", body: "{}" });
assert.equal(failedCreate.status, 503);
assert.equal((await failedCreate.json()).detail, "模拟服务暂不可用");
const retriedCreate = await window.fetch("https://preview.invalid/api/investigation-workspaces", { method: "POST", body: "{}" });
assert.equal(retriedCreate.ok, true);
assert.match((await retriedCreate.json()).workspace_session_id, /^investigation-session:/);
console.log("PASS: failed creation fixture recovers on retry");

const publisherResult = fixture.previewOutputs[0];
const savePublisher = () => window.fetch("https://preview.invalid/api/monitored-users/from-audit-result", {
  method: "POST", body: JSON.stringify({ audit_result_id: publisherResult.id })
});
const savedPublisher = await (await savePublisher()).json();
assert.equal((await (await savePublisher()).json()).item.id, savedPublisher.item.id);
const focused = await (await window.fetch("https://preview.invalid/api/monitored-users")).json();
assert.equal(focused.items.length, 1);
assert.equal(focused.items[0].display_name, publisherResult.author.nickname);
assert.deepEqual(focused.items[0].suspected_related_accounts, []);
const folders = await (await window.fetch("https://preview.invalid/api/monitored-user-folders")).json();
assert.deepEqual(folders.items[0].members, [savedPublisher.item.id]);
console.log("PASS: direct publisher preview saves without comment relations and avoids duplicates");

const topic = "共同调查主题";
const grouped = await (await window.fetch("https://preview.invalid/api/monitored-users/from-audit-result", {
  method: "POST", body: JSON.stringify({ audit_result_id: publisherResult.id, topic_title: topic })
})).json();
assert.equal(grouped.folder.title, topic);
const defaults = await (await window.fetch(`https://preview.invalid/api/monitored-user-folders?source_job_id=${publisherResult.job_id}`)).json();
assert.equal(defaults.default_title, topic);
const linked = await (await window.fetch("https://preview.invalid/api/monitored-users/comment-relation", {
  method: "POST", body: JSON.stringify({ topic_title: topic, relation_context: {
    parent_audit_result_id: publisherResult.id, source_comment_id: publisherResult.comments[0].comment_id
  } })
})).json();
assert.deepEqual(linked.folder, grouped.folder);
assert.equal(linked.monitored_user_id, grouped.item.id);
const linkedAccounts = await (await window.fetch("https://preview.invalid/api/monitored-users")).json();
assert.equal(linkedAccounts.items.length, 1);
assert.equal(linkedAccounts.items[0].suspected_related_accounts.length, 1);
console.log("PASS: publisher and comment preview share topic defaults, existing folders and parent account");

const profileTarget = { display_name: "示例关联账号", profile_url: "https://www.douyin.com/user/preview-related-account" };
const profileWorkspace = await (await window.fetch("https://preview.invalid/api/investigation-workspaces", {
  method: "POST", body: JSON.stringify({ profile_target: profileTarget })
})).json();
const profileState = await (await window.fetch(`https://preview.invalid/api/investigation-workspaces/${encodeURIComponent(profileWorkspace.workspace_session_id)}/state`)).json();
assert.equal(profileState.workspace.monitored_target.profile_url, profileTarget.profile_url);
assert.deepEqual(profileState.messages, []);
const focusWorkspace = await (await window.fetch("https://preview.invalid/api/investigation-workspaces", {
  method: "POST", body: JSON.stringify({ monitored_user_id: savedPublisher.item.id })
})).json();
assert.equal(focusWorkspace.monitored_target.id, savedPublisher.item.id);
console.log("PASS: all profile entries reuse workspace creation and preserve target without auto-submitting turns");
