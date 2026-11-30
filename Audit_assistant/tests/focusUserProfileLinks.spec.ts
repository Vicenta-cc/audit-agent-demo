import { expect, test, type Page, type Route } from "@playwright/test";

const now = "2026-11-09T10:00:00+08:00";

test.beforeEach(async ({ context, page }) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  await page.route("**/api/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/auth/config") return route.fulfill({ json: { enabled: true } });
    if (path === "/api/auth/me") return route.fulfill({ json: { user: {
      id: "user-1", username: "tester", role: "admin", status: "active",
      activation_mode: "created_at", validity_started_at: now, expires_at: null,
      created_at: now, updated_at: now
    } } });
    if (path === "/api/auth/csrf") return route.fulfill({ json: { csrf_token: "csrf" } });
    if (path === "/api/investigation-workspaces") return route.fulfill({ json: { items: [], has_more: false } });
    if (path === "/api/historical-report-workspaces") return route.fulfill({ json: { items: [] } });
    if (path === "/api/monitored-users") return route.fulfill({ json: { items: [{
      id: "focus-main", platform: "dy", display_name: "重点账号",
      public_douyin_id: "douyin-main", sec_uid: "sec-main",
      profile_url: "https://www.douyin.com/user/sec-main", author: { nickname: "重点账号" },
      suspected_related_accounts: [
        { id: "rel-a", platform: "dy", display_name: "同名账号", public_douyin_id: "same-a", sec_uid: "sec-a", profile_url: "https://www.douyin.com/user/sec-a", source_comment_id: "comment-a", analysis_status: "linked" },
        { id: "rel-b", platform: "dy", display_name: "同名账号", public_douyin_id: "same-b", sec_uid: "sec-b", profile_url: "https://www.douyin.com/user/sec-b", source_comment_id: "comment-b", analysis_status: "linked" },
        { id: "rel-c", platform: "dy", display_name: "无主页账号", public_douyin_id: "public-only", sec_uid: "", profile_url: "", source_comment_id: "comment-c", analysis_status: "linked" },
        { id: "rel-d", platform: "dy", display_name: "仅有昵称", public_douyin_id: "", sec_uid: "", profile_url: "", source_comment_id: "comment-d", analysis_status: "linked" },
        { id: "rel-e", platform: "xhs", display_name: "非抖音账号", public_douyin_id: "wrong-label", sec_uid: "not-douyin", profile_url: "https://www.douyin.com/user/not-douyin", source_comment_id: "comment-e", analysis_status: "linked" },
        { id: "rel-f", platform: "dy", display_name: "伪造主页账号", public_douyin_id: "spoofed-url", sec_uid: "spoofed-url", profile_url: "https://example.com/user/spoofed-url", source_comment_id: "comment-f", analysis_status: "linked" },
        ...["undefined", "NuLL", "None", "0", "12345", "broken%2Fuid"].map((id) => ({
          id: `invalid-${id}`, platform: "dy", display_name: `无效标识 ${id}`,
          profile_url: `https://www.douyin.com/user/${id}`, analysis_status: "linked"
        }))
      ]
    }] } });
    if (path === "/api/audit-results") return route.fulfill({ json: riskPage([]) });
    if (path === "/api/me/task-quota") return route.fulfill({ json: { enabled: false } });
    return route.fulfill({ json: { items: [] } });
  });
});

test("focus users use public Douyin ids and each relation row's own trusted profile URL", async ({ page }) => {
  const penetrationRequests: string[] = [];
  page.on("request", (request) => {
    if (new URL(request.url()).pathname === "/api/comment-risk-users") {
      penetrationRequests.push(request.url());
    }
  });
  await page.goto("/users");

  await expect(page.getByRole("tab", { name: /用户穿透/ })).toHaveCount(0);

  const mainLink = page.getByRole("link", { name: "重点账号" }).first();
  await expect(mainLink).toHaveAttribute("href", "https://www.douyin.com/user/sec-main");
  await expect(mainLink).toHaveAttribute("target", "_blank");
  await expect(mainLink).toHaveAttribute("rel", "noopener noreferrer");
  await expect(page.getByRole("link", { name: "抖音号：douyin-main" })).toBeVisible();

  await page.getByRole("button", { name: "复制抖音号" }).click();
  await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe("douyin-main");
  await expect(page.getByText("抖音号已复制", { exact: true })).toBeVisible();

  await page.getByRole("button", { name: "关联账号", exact: true }).click();
  const sameNameLinks = page.getByRole("link", { name: "打开同名账号的抖音主页" });
  await expect(sameNameLinks).toHaveCount(2);
  await expect(sameNameLinks.nth(0)).toHaveAttribute("href", "https://www.douyin.com/user/sec-a");
  await expect(sameNameLinks.nth(1)).toHaveAttribute("href", "https://www.douyin.com/user/sec-b");
  await expect(sameNameLinks.nth(0)).toHaveAttribute("target", "_blank");
  await expect(sameNameLinks.nth(0)).toHaveAttribute("rel", "noopener noreferrer");
  const noProfile = page.locator(".related-comment-item-compact").filter({ hasText: "无主页账号" });
  await expect(noProfile.getByRole("link")).toHaveCount(0);
  await expect(noProfile.getByText("主页链接不可用", { exact: true })).toBeVisible();
  const nicknameOnly = page.locator(".related-comment-item-compact").filter({ hasText: "仅有昵称" });
  await expect(nicknameOnly.getByRole("link")).toHaveCount(0);
  await expect(nicknameOnly.getByText("抖音号：未提供", { exact: true })).toBeVisible();
  const nonDouyin = page.locator(".related-comment-item-compact").filter({ hasText: "非抖音账号" });
  await expect(nonDouyin.getByRole("link")).toHaveCount(0);
  await expect(nonDouyin.getByText(/抖音号/)).toHaveCount(0);
  const spoofedProfile = page.locator(".related-comment-item-compact").filter({ hasText: "伪造主页账号" });
  await expect(spoofedProfile.getByRole("link")).toHaveCount(0);
  await expect(spoofedProfile.getByText("主页链接不可用", { exact: true })).toBeVisible();
  const invalidProfiles = page.locator(".related-comment-item-compact").filter({ hasText: "无效标识" });
  await expect(invalidProfiles).toHaveCount(6);
  await expect(invalidProfiles.getByRole("link")).toHaveCount(0);
  expect(penetrationRequests).toHaveLength(0);
});

test("signed-in account list can retry a failure without showing demo accounts", async ({ page }) => {
  let available = false;
  await page.route("**/api/monitored-users", route => {
    if (available) return route.fallback();
    return route.fulfill({ status: 503, json: { detail: "监控对象暂时不可用" } });
  });
  await page.goto("/users");
  await expect(page.getByText("监控对象暂时不可用", { exact: true })).toBeVisible();
  available = true;
  await page.getByRole("button", { name: "重试" }).click();
  await expect(page.getByRole("link", { name: "重点账号", exact: true })).toBeVisible();
  await expect(page.getByRole("tab", { name: /用户穿透/ })).toHaveCount(0);
});

const asOf = new Date().toISOString();

function riskRow(id: number, daysOld: number, jobId: string) {
  return {
    id, audit_result_id: id, job_id: jobId, content_title: `风险样本 ${id}`,
    risk_level: "high", decision: "reject", author: { sec_uid: "sec-main" },
    analyzed_at: new Date(Date.parse(asOf) - daysOld * 86_400_000).toISOString(),
  };
}

function riskPage(
  items: ReturnType<typeof riskRow>[],
  latest: ReturnType<typeof riskRow> | null = null,
  total = items.length,
) {
  return {
    items, total, recent_count: latest ? 1 : 0, high_risk_count: latest ? 1 : 0,
    medium_risk_count: 0, pending_review_count: 0, latest_risk: latest, as_of: asOf,
  };
}

// The old job-scoped query has no matching output. A different investigation
// does have outputs for the same monitored account in its authorized window.
async function stubAccountRisks(page: Page, reply: (route: Route, query: URLSearchParams) => Promise<void>) {
  await page.route("**/api/monitored-users", route => route.fulfill({ json: { items: [{
    id: "focus-main", platform: "dy", display_name: "重点账号", public_douyin_id: "douyin-main",
    sec_uid: "sec-main", source_job_id: "source", suspected_related_accounts: [],
  }] } }));
  await page.route("**/api/jobs/source", route => route.fulfill({ json: { id: "source", status: "completed" } }));
  await page.route("**/api/audit-results?**", route => {
    const query = new URL(route.request().url()).searchParams;
    if (query.get("monitored_user_id") !== "focus-main") return route.fulfill({ json: { items: [], total: 0 } });
    return reply(route, query);
  });
}

test("focus user shows another investigation's recent output and paginates older history on a fixed snapshot", async ({ page }) => {
  const rows = Array.from({ length: 21 }, (_, i) => riskRow(i + 1, i === 0 ? 2 : 60 + i, "other-job"));
  const offsets: number[] = [];
  let failedPage = false;
  await stubAccountRisks(page, async (route, query) => {
    const offset = Number(query.get("offset") ?? 0);
    offsets.push(offset);
    expect(query.get("job_id")).toBeNull();
    expect(query.get("limit")).toBe("20");
    if (offset) {
      expect(query.get("as_of")).toBe(asOf);
      if (!failedPage) {
        failedPage = true;
        return route.fulfill({ status: 503, json: { detail: "历史页暂不可读" } });
      }
    }
    await route.fulfill({ json: riskPage(rows.slice(offset, offset + 20), rows[0], rows.length) });
  });
  await page.goto("/users");
  await expect(page.locator(".latest-risk-compact").getByText("风险样本 1", { exact: true })).toBeVisible();
  await expect(page.locator(".account-summary-metrics")).toContainText("1 条");
  await expect(page.locator(".history-card").getByText("风险样本 2", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "风险产出", exact: true }).click();
  await expect(page.getByText("风险样本 20", { exact: true })).toBeVisible();
  await expect(page.getByText("风险样本 21", { exact: true })).toHaveCount(0);
  await expect(page.locator(".history-card")).toContainText(/近\s*365\s*天.*21\s*条/);
  const next = page.getByRole("button", { name: "下一页" });
  await next.click();
  await expect(page.getByText("风险样本 20", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: /重试/ }).click();
  await expect(page.getByText("风险样本 21", { exact: true })).toBeVisible();
  await expect(page.getByText("风险样本 20", { exact: true })).toHaveCount(0);
  expect(offsets[0]).toBe(0);
  expect(offsets.filter(offset => offset !== 0)).toEqual([20, 20]);
});

test("timeline uses the account risk query across investigations", async ({ page }) => {
  const queries: URLSearchParams[] = [];
  await stubAccountRisks(page, async (route, query) => {
    queries.push(query);
    const risk = riskRow(17, 2, "other-job");
    return route.fulfill({ json: riskPage([risk], risk, 1) });
  });
  await page.goto("/users");
  await page.getByRole("button", { name: "监控时间线", exact: true }).click();
  await expect(page.locator(".timeline-list")).toContainText("风险样本 17");
  expect(queries.some(query => query.get("limit") === "1000" && !query.has("job_id"))).toBe(true);
});

test("a focus user can have history even when the recent risk count is zero", async ({ page }) => {
  await stubAccountRisks(page, route => route.fulfill({ json: riskPage([riskRow(2, 60, "other-job")]) }));
  await page.goto("/users");
  await expect(page.locator(".account-summary-metrics")).toContainText("0 条");
  await expect(page.locator(".latest-risk-compact")).toContainText(/近\s*30\s*天/);
  await expect(page.locator(".latest-risk-compact")).not.toContainText("风险样本 2");
  await expect(page.locator(".history-card").getByText("风险样本 2", { exact: true })).toBeVisible();
});

test("unread or failed risk details do not display a zero or a clean result, and retry can return a real empty result", async ({ page }) => {
  let release!: () => void;
  const released = new Promise<void>(resolve => { release = resolve; });
  let available = false;
  let attempts = 0;
  await stubAccountRisks(page, async route => {
    if (!available) {
      attempts++;
      await released;
      return route.fulfill({ status: 503, json: { detail: "暂时无法读取审核结果" } });
    }
    await route.fulfill({ json: riskPage([]) });
  });
  await page.goto("/users");
  try {
    await expect.poll(() => attempts).toBeGreaterThan(0);
    await expect(page.getByText(/加载.*风险|风险.*加载/).first()).toBeVisible();
    await expect(page.getByText("0 条", { exact: true })).toHaveCount(0);
    await expect(page.getByText(/未发现高危内容|暂无历史产出记录/)).toHaveCount(0);
  } finally {
    release();
  }
  const retry = page.getByRole("button", { name: /重试/ }).first();
  await expect(retry).toBeVisible();
  await expect(page.getByText("0 条", { exact: true })).toHaveCount(0);
  await expect(page.getByText(/未发现高危内容|暂无历史产出记录/)).toHaveCount(0);
  available = true;
  await retry.click();
  await expect(page.locator(".account-summary-metrics")).toContainText("0 条");
  await expect(page.locator(".history-card")).toContainText(/近\s*365\s*天暂无风险产出记录/);
  await expect(retry).toHaveCount(0);
});

test("refresh keeps prior risk data when the new read fails and source job metadata is unavailable", async ({ page }) => {
  const row = riskRow(7, 1, "other-job");
  let available = true;
  await stubAccountRisks(page, route => available
    ? route.fulfill({ json: riskPage([row], row) })
    : route.fulfill({ status: 503, json: { detail: "审核结果读取失败" } }));
  await page.route("**/api/jobs/source", route => route.fulfill({ status: 404, json: { detail: "已归档" } }));
  await page.goto("/users");
  const latest = page.locator(".latest-risk-compact").getByText("风险样本 7", { exact: true });
  await expect(latest).toBeVisible();
  available = false;
  await page.locator(".account-header-card").getByRole("button", { name: "刷新数据" }).click();
  await expect(page.getByText(/保留.*上次/).first()).toBeVisible();
  await expect(latest).toBeVisible();
  await expect(page.locator(".account-summary-metrics")).toContainText("1 条");
  await expect(page.getByText(/已刷新真实监控数据/)).toHaveCount(0);
});

test("an older API response cannot display unrelated audit results as this account's history", async ({ page }) => {
  const unrelated = { ...riskRow(99, 3, "unrelated-job"), author: { sec_uid: "unrelated-author" } };
  await stubAccountRisks(page, route => route.fulfill({
    json: { items: [unrelated], total: 1, next_after_id: 99 },
  }));
  await page.goto("/users");
  await expect(page.getByText("风险产出读取失败，请重试", { exact: true })).toBeVisible();
  await expect(page.getByText("风险样本 99", { exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "风险产出", exact: true }).click();
  await expect(page.getByText("风险样本 99", { exact: true })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "重试" })).toBeVisible();
});

test("open a separate investigation with the selected profile as an editable first message", async ({ page }) => {
  const id = "investigation-session:from-monitored-account";
  const target = { id: "focus-main", display_name: "已核实的重点账号", profile_url: "https://www.douyin.com/user/canonical-main" };
  const workspace = { workspace_session_id: id, status: "active", created_at: now, updated_at: now, monitored_target: target };
  let creates = 0;
  const sent: string[] = [];
  await page.route("**/api/investigation-workspaces", async route => {
    if (route.request().method() !== "POST") return route.fallback();
    expect(route.request().postDataJSON()).toMatchObject({ monitored_user_id: target.id });
    creates++;
    return route.fulfill({ json: workspace });
  });
  await page.route("**/api/investigation-workspaces/*/state", route => route.fulfill({ json: {
    workspace, messages: [], latest_turn: null, draft_artifact: null, run: null,
    report_messages: [], latest_report_turn: null, activity_events: []
  } }));
  await page.route("**/api/investigation-workspaces/*/turns", route => {
    expect(decodeURIComponent(new URL(route.request().url()).pathname)).toBe(`/api/investigation-workspaces/${id}/turns`);
    sent.push(route.request().postDataJSON().content);
    return route.fulfill({ json: { turn_id: "focus-first-turn", status: "running", updated_at: now } });
  });
  await page.goto("/users");
  await page.getByRole("button", { name: "调查该重点用户" }).evaluate((button: HTMLButtonElement) => {
    button.click();
    button.click();
  });
  await expect(page).toHaveURL(new RegExp(encodeURIComponent(id)));
  const composer = page.locator("textarea.inv-main-input");
  await expect(composer).toBeFocused();
  const draft = await composer.inputValue();
  expect(draft).toContain(target.profile_url);
  expect(draft).toContain(target.display_name);
  expect(creates).toBe(1);
  await page.reload();
  await expect(composer).toHaveValue(draft);
  expect(sent).toEqual([]);
  await composer.fill("");
  await expect(page.getByRole("button", { name: "发送消息" })).toBeDisabled();
  const edited = "请调查暑期景区退票投诉";
  await composer.fill(edited);
  await page.getByRole("button", { name: "发送消息" }).click();
  await expect.poll(() => sent).toEqual([edited]);
});

test("the real comment action saves a named folder, handles retries and opens the publisher's relations", async ({ page }) => {
  const longTitle = "核查景区暑期双人票与亲子套票在直播推广团购和预约页面中的入园时段与附加费用";
  const folder = { id: "folder-1", title: "票券核查", region: "", members: ["focus-main"] };
  let foldersAvailable = false;
  let saves = 0;
  await page.route("**/api/jobs/job-1", route => route.fulfill({ json: { id: "job-1", display_name: longTitle, platform: "dy", status: "completed" } }));
  await page.route("**/api/audit-results/61?*", route => route.fulfill({ json: {
    audit_result: { id: 61, audit_result_id: 61, job_id: "job-1", platform: "dy", content_title: "景区双人票",
      author: { nickname: "重点账号", user_unique_id: "douyin-main" },
      comments: [{ comment_id: "c1", nickname: "评论账号", content: "请问周末使用条件？", user_unique_id: "reviewer" }] },
    evidence_groups: [], is_historical_config: false
  } }));
  await page.route("**/api/monitored-user-folders*", route => {
    const job = new URL(route.request().url()).searchParams.get("source_job_id");
    if (job && !foldersAvailable) return route.fulfill({ status: 503, json: { detail: "主题暂时不可用" } });
    return route.fulfill({ json: { items: saves === 2 ? [folder] : [], task_title: job ? longTitle : "", default_title: job ? longTitle : "" } });
  });
  await page.route("**/api/monitored-users/comment-relation", async route => {
    const body = route.request().postDataJSON();
    expect(body.topic_title).toBe(folder.title);
    expect(body.relation_context).toMatchObject({ source_comment_id: "c1", source_job_id: "job-1", parent_audit_result_id: 61 });
    if (++saves === 1) return route.fulfill({ status: 503, json: { detail: "暂时无法保存" } });
    return route.fulfill({ json: { folder, monitored_user_id: "focus-main", relation: { monitored_user_id: "focus-main" } } });
  });
  await page.goto("/tasks/job-1/outputs/61#comments");
  const link = page.locator(".detail-comment-card").getByRole("button", { name: "关联", exact: true });
  await link.click();
  const modal = page.getByRole("dialog", { name: "关联评论账号" });
  await expect(modal.getByRole("alert")).toContainText("主题暂时不可用");
  foldersAvailable = true;
  await modal.getByRole("button", { name: "重新读取" }).click();
  const title = modal.getByLabel("归入主题", { exact: true });
  await expect(title).toHaveValue(longTitle);
  await modal.getByRole("button", { name: "取消" }).click();
  expect(saves).toBe(0);
  await link.click();
  await title.fill(folder.title);
  await modal.getByRole("button", { name: "确认关联" }).click();
  await expect(modal.getByRole("alert")).toContainText("暂时无法保存");
  await expect(title).toHaveValue(folder.title);
  await modal.getByRole("button", { name: "确认关联" }).click();
  await page.getByRole("button", { name: "查看文件夹" }).click();
  await expect(page).toHaveURL(/\/users$/);
  const group = page.locator(".focus-folder-group").filter({ has: page.getByRole("button", { name: /票券核查/ }) });
  await expect(group.locator("[aria-current=true]")).toContainText("重点账号");
  await expect(page.locator(".account-tab.is-active")).toHaveText("关联账号");
  await page.reload();
  await expect(page.getByRole("button", { name: /票券核查/ })).toBeVisible();
  expect(saves).toBe(2);
});
