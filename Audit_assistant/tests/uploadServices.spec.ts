import { expect, test } from "@playwright/test";
import { uploadInvestigationAttachment, investigationAttachmentUrl, sendInvestigationCreationTurn } from "../src/services/investigationCreation";

const attachment = { id: "attachment:one", filename: "同名.png", media_type: "image", content_type: "image/png", size: 3, sha256: "a".repeat(64), status: "ready", created_at: "2026-12-04T00:00:00Z" };

test("multipart upload preserves existing authorization, cancellation and retry identity", async () => {
  const originalFetch = globalThis.fetch;
  const originalWindow = Object.getOwnPropertyDescriptor(globalThis, "window");
  const calls: RequestInit[] = [];
  Object.defineProperty(globalThis, "window", { configurable: true, value: {
    XHS_AUDIT_API_BASE: "http://api.test", location: { origin: "http://ui.test" },
    sessionStorage: { getItem: (key: string) => key.includes("csrf") ? "csrf" : "user-one" }
  } });
  globalThis.fetch = async (_url, init) => {
    calls.push(init!);
    return new Response(JSON.stringify({ attachment }), { headers: { "X-Application-User": "user-one" } });
  };
  try {
    const file = new File(["png"], "同名.png", { type: "image/png" });
    const signal = new AbortController().signal;
    for (let i = 0; i < 2; i++) expect(await uploadInvestigationAttachment("session:one", file, "same-key", signal)).toEqual(attachment);
    for (const call of calls) {
      expect(call.credentials).toBe("include");
      expect(call.signal).toBe(signal);
      expect(call.headers).toMatchObject({ "Idempotency-Key": "same-key", "X-CSRF-Token": "csrf", "X-Application-User": "user-one" });
      expect(call.headers).not.toHaveProperty("Content-Type");
      expect(call.body).toBeInstanceOf(FormData);
      const uploaded = (call.body as FormData).get("file") as File;
      expect(uploaded.name).toBe(file.name);
      expect(await uploaded.text()).toBe("png");
    }
    expect(investigationAttachmentUrl("session:one", "attachment:one")).toBe("http://api.test/api/investigation-workspaces/session%3Aone/attachments/attachment%3Aone");
    calls.length = 0;
    await sendInvestigationCreationTurn("session:one", { clientMessageId: "message:one", content: "", attachmentIds: [attachment.id] });
    expect(JSON.parse(calls[0].body as string)).toEqual({ client_message_id: "message:one", content: "", attachment_ids: [attachment.id] });
    await sendInvestigationCreationTurn("session:one", { clientMessageId: "message:two", content: "现有文本" });
    expect(JSON.parse(calls[1].body as string)).toEqual({ client_message_id: "message:two", content: "现有文本" });
  } finally {
    globalThis.fetch = originalFetch;
    if (originalWindow) Object.defineProperty(globalThis, "window", originalWindow);
    else Reflect.deleteProperty(globalThis, "window");
  }
});

test("existing report page explicitly displays uploaded account and comment non-applicability", async ({ page }) => {
  const section = (kind: string, i: number) => ({ section_ref: `section-${i}`, section_number: String(i), title: kind === "account_activity_overview" ? "账号活动" : "审核统计", presentation_kind: kind, section_type: kind, paragraphs: [] });
  await page.route("**/api/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/auth/config") return route.fulfill({ json: { enabled: false } });
    if (path.endsWith("/presentation-projection")) return route.fulfill({ json: {
      schema_version: "r31-report-presentation/v1",
      report_metadata: { title: "上传素材审核报告", source_name: "上传文件", status: "published", published_at: "2026-12-04", template_kind: "unified_audit", platform: { status: "unavailable" }, scope: { status: "unavailable" } },
      investigation_summary: { status: "available", paragraphs: [] },
      statistics: { canonical_posts: 2, independently_reviewed_comments: null, comment_own_risk: null, comments_applicability: "not_applicable", accounts_applicability: "not_applicable", decision: { pass: 2, review: 0, reject: 0 }, risk_level: { high: 0, medium: 0, low: 0, none: 2 }, evidence: { direct: 0, indirect: 0, counter: 0 } },
      accounts: { status: "not_applicable", index: { available: false, total_count: null } },
      ordered_sections: [section("audit_risk_statistics", 1), section("account_activity_overview", 2)],
      appendix: { available: true, post_count: 2, direct_evidence_count: 0 }
    } });
    return route.fulfill({ json: { items: [] } });
  });
  await page.goto("/investigation/upload-test/report?report=report-version%3Aupload-test");
  await expect(page.getByRole("heading", { name: "上传素材审核报告", exact: true })).toBeVisible();
  await expect(page.getByText("不适用（上传素材不包含平台评论）", { exact: true })).toBeVisible();
  await expect(page.getByText("不适用（上传素材不包含平台账号信息）", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: /查看全部.*账号/ })).toHaveCount(0);
  await expect(page.getByText("已完成独立审核评论 0", { exact: false })).toHaveCount(0);
});
