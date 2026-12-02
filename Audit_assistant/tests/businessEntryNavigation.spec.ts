import { expect, test } from "@playwright/test";

const sessionId = "investigation-session:navigation-test";
const detailPath = "/tasks/example/outputs/1";

test.beforeEach(async ({ page }) => {
  await page.route("**/api/**", route => {
    const url = new URL(route.request().url());
    const payloads: Record<string, unknown> = {
      "/api/auth/config": { enabled: true },
      "/api/jobs": [],
      "/api/audit-results": { items: [], total: 0 },
      "/api/auth/me": { user: { id: "test", username: "test", role: "admin" } },
      "/api/auth/csrf": { csrf_token: "test" },
      "/api/investigation-workspaces": { items: [{ workspace_session_id: sessionId,
        title: "导航测试会话", updated_at: "2026-11-06T00:00:00Z" }], has_more: false },
    };
    if (url.pathname.includes("/state")) {
      const workspaceId = decodeURIComponent(url.pathname.split("/").at(-2)!);
      return route.fulfill({ json: {
        workspace: { workspace_session_id: workspaceId },
        messages: workspaceId === sessionId ? [{ id: "navigation-message", role: "user",
          content: "导航测试会话", created_at: "2026-11-06T00:00:00Z" }] : [],
        report_messages: [], activity_events: [],
      } });
    }
    if (url.pathname.startsWith("/api/jobs/")) return route.fulfill({ status: 404, json: { detail: "test" } });
    return route.fulfill({ json: payloads[url.pathname] ?? { items: [] } });
  });
});

for (const [link, path, title] of [
  ["监控任务", "/tasks", "监控任务"],
  ["风险研判", "/risk", "风险研判"],
  ["重点用户", "/users", "重点用户管理"],
  ["采集账号", "/crawler-accounts", "采集账号管理"],
]) {
  test(`${link} stays selected when sessions load and after refresh`, async ({ page }) => {
    const assertEntry = async () => {
      await expect(page.getByText("导航测试会话", { exact: true })).toBeVisible();
      await expect(page.locator(".inv-center-header").getByText(title, { exact: true })).toBeVisible();
      expect(new URL(page.url()).pathname.replace(/\/+$/, "")).toBe(path);
      await expect(page.locator(".top-navigation")).toHaveCount(0);
      await expect(page.locator(".inv-business-nav").getByRole("button", { name: "配置底座", exact: true })).toHaveCount(0);
    };
    await page.goto(detailPath);
    await page.locator(".inv-business-nav").getByRole("button", { name: link, exact: true }).click();
    await assertEntry();
    await page.reload();
    await assertEntry();
    await page.goBack();
    expect(new URL(page.url()).pathname).toBe(detailPath);
    await page.goForward();
    await assertEntry();
    await page.getByRole("button", { name: "返回调查对话" }).click();
    await expect(page).toHaveURL(new RegExp(encodeURIComponent(sessionId) + "$"));
    await page.goto(`${path}/`);
    await assertEntry();
    await page.reload();
    await assertEntry();
  });
}


test("resource sidebar entries switch managers and return to the current investigation draft", async ({ page }) => {
  await page.goto(`/investigation/${encodeURIComponent(sessionId)}`);
  const draft = "切换知识管理页面时保留这条草稿";
  await page.locator("textarea").fill(draft);
  const sidebar = page.locator(".inv-business-nav");
  for (const [name, view] of [["审核规则", "audit-rules"], ["黑话库", "slang-library"]]) {
    const entry = sidebar.getByRole("button", { name, exact: true });
    await entry.click();
    await expect(entry).toHaveClass(/is-active/);
    await expect(page.getByRole("button", { name: `新建${name}`, exact: true })).toBeVisible();
    expect(new URL(page.url()).searchParams.get("view")).toBe(view);
  }
  await page.goBack();
  await expect(page.getByRole("button", { name: "新建审核规则", exact: true })).toBeVisible();
  await page.getByRole("button", { name: "返回调查对话" }).click();
  await expect(page).toHaveURL(new RegExp(encodeURIComponent(sessionId) + "$"));
  await expect(page.locator("textarea")).toHaveValue(draft);
});

for (const [path, name] of [
  ["/investigation?view=audit-rules", "审核规则"],
  ["/investigation?view=slang-library", "黑话库"],
  ["/knowledge-center", "审核规则"],
  ["/rule-assistant/rulesets", "审核规则"],
  ["/rule-assistant/lexicons", "黑话库"],
]) {
  test(`${path} opens the resource manager and survives refresh`, async ({ page }) => {
    const entry = page.locator(".inv-business-nav").getByRole("button", { name, exact: true });
    const create = page.getByRole("button", { name: `新建${name}`, exact: true });
    await page.goto(path);
    await expect(entry).toHaveClass(/is-active/);
    await expect(create).toBeVisible();
    await page.reload();
    await expect(entry).toHaveClass(/is-active/);
    await expect(create).toBeVisible();
  });
}

test("old rule structure links select the requested rule set", async ({ page }) => {
  const ids = ["ruleset-first", "ruleset-target"];
  await page.route("**/api/resource-library/ruleset**", route => {
    const id = new URL(route.request().url()).pathname.split("/").pop();
    if (id === "ruleset") return route.fulfill({ json: { items: ids.map(id => ({ id })), has_more: false } });
    return route.fulfill({ json: { id, kind: "ruleset", editable: false, version: 1,
      content: { name: id, domain: "测试", general_exemptions: [], categories: [] } } });
  });
  await page.goto("/rule-assistant/structure/ruleset-target");
  const target = page.getByRole("heading", { name: "ruleset-target", exact: true });
  await expect(target).toBeVisible();
  await page.reload();
  await expect(target).toBeVisible();
});

test("business pages and browser history preserve the investigation draft", async ({ page }) => {
  await page.goto(`/investigation/${encodeURIComponent(sessionId)}`);
  const draft = "继续核对风险来源，保留这条未发送的调查草稿。";
  await page.locator("textarea").fill(draft);
  await page.locator(".inv-business-nav").getByRole("button", { name: "监控任务", exact: true }).click();
  await expect(page).toHaveURL(/\/tasks$/);
  await page.locator(".inv-business-nav").getByRole("button", { name: "风险研判", exact: true }).click();
  await expect(page).toHaveURL(/\/risk$/);
  await page.getByRole("button", { name: "返回调查对话" }).click();
  await expect(page).toHaveURL(new RegExp(encodeURIComponent(sessionId) + "$"));
  await expect(page.locator("textarea")).toHaveValue(draft);
  await page.goBack();
  await expect(page).toHaveURL(/\/risk$/);
  await page.goForward();
  await expect(page.locator("textarea")).toHaveValue(draft);
});


for (const [entry, path] of [["监控任务", "/tasks"], ["风险研判", "/risk"]]) {
  test(`${entry} shows creation failure and retries without losing the original draft`, async ({ page }) => {
    const newSessionId = "investigation-session:creation-retry";
    let attempts = 0;
    await page.route("**/api/investigation-workspaces", route => {
      if (route.request().method() !== "POST") return route.fallback();
      attempts++;
      return attempts === 1
        ? route.fulfill({ status: 503, json: { detail: "模拟服务暂不可用" } })
        : route.fulfill({ json: { workspace_session_id: newSessionId } });
    });
    await page.goto(`/investigation/${encodeURIComponent(sessionId)}`);
    const draft = "新建失败后仍要保留原调查草稿";
    await page.locator("textarea").fill(draft);
    await page.locator(".inv-business-nav").getByRole("button", { name: entry, exact: true }).click();
    await page.getByRole("button", { name: "新建调查", exact: true }).click();
    const failure = page.getByRole("alert").filter({ hasText: "新调查创建失败" });
    await expect(failure).toContainText("模拟服务暂不可用");
    expect(new URL(page.url()).pathname).toBe(path);
    await failure.getByRole("button", { name: "重试", exact: true }).click();
    await expect(page).toHaveURL(new RegExp(encodeURIComponent(newSessionId) + "$"));
    await expect(failure).toHaveCount(0);
    expect(attempts).toBe(2);
    await page.locator(".inv-session-item").filter({ hasText: "导航测试会话" }).click();
    await expect(page.locator("textarea")).toHaveValue(draft);
    await expect(page.getByText("新调查创建失败：模拟服务暂不可用", { exact: true })).toHaveCount(0);
  });
}
