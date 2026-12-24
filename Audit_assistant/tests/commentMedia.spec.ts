import { expect, test } from "@playwright/test";

for (const report of [false, true]) {
  test(`HEIC primary previews render in evidence and both comment lists (${report ? "report" : "task"})`, async ({ page }) => {
    const original = "https://comment-assets.example/actually-heic.gif";
    const gif = "https://comment-assets.example/animation.gif";
    const asset = "comment_media_prepared/fixture/primary.jpg";
    const assetBase = report ? "/api/report-versions/report/posts/post/assets" : "/api/jobs/time-preview/assets";
    const preview = `${assetBase}?path=${encodeURIComponent(asset)}`;
    const media = { resource_id: "heic", audit_status: "completed", source_format: "HEIC", coverage: "primary_image", asset_rel: asset };
    const comments = [{
      comment_id: "heic", nickname: "主图评论", pictures: [original, gif],
      media_contract_version: "comment-media-v1", audit_status: "completed",
      media_audits: [media, { resource_id: "gif", audit_status: "completed", coverage: "sampled", asset_rel: "gif-sheet.jpg" }],
      coverage_summary: { description: "HEIC仅审核静态主图，不覆盖其他画面；仅代表审核范围内判断" }
    }, ...Array.from({ length: 20 }, (_, index) => ({ comment_id: String(index), content: `普通评论${index}` }))];
    await page.route("https://comment-assets.example/**", route => route.fulfill({ status: 404, body: "" }));
    let previewRequests = 0;
    await page.route("**/api/**", async route => {
      const url = new URL(route.request().url());
      if (url.pathname === assetBase) {
        expect(url.searchParams.get("path")).toBe(asset);
        previewRequests++;
        // The decoder's real HEIC->JPEG output is covered by test_comment_media_heic.py.
        await route.fulfill({ contentType: "image/png", body: Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p1sAAAAASUVORK5CYII=", "base64") });
      } else if (url.pathname === (report ? "/api/report-versions/report/posts/post/audit-detail" : "/api/audit-results/123")) {
        await route.fulfill({ json: {
          audit_result: { audit_result_id: 123, job_id: "time-preview", title: "HEIC主图展示", risk_level: "high", comments },
          evidence_groups: [{ type: "comment", items: [{ id: "comment:heic/finding:1", comment_id: "heic", evidence_risk_level: "high", content: "主图证据" }] }]
        } });
      } else await route.fulfill({ status: 404, json: {} });
    });
    await page.goto("/");
    // Check mapping before filtering/deduplication, plus incomplete and legacy receipts.
    const normalized = await page.evaluate(async ({ original, gif, media }) => {
      const { normalizeComments } = await import("/src/features/task-outputs/TaskOutputDetailPage.tsx");
      const base = { media_contract_version: "comment-media-v1", audit_status: "completed" };
      return normalizeComments([
        { ...base, comment_id: "duplicates", pictures: [gif, gif, original], media_audits: [{ resource_id: "1", audit_status: "failed" }, { resource_id: "2", audit_status: "failed" }, media] },
        { ...base, comment_id: "invalid", pictures: ["javascript:void(0)", original], media_audits: [{ resource_id: "1", audit_status: "failed" }, media] },
        { ...base, comment_id: "incomplete", pictures: [gif, original], media_audits: [media] },
        { ...base, comment_id: "json", pictures: JSON.stringify([original]), media_audits: [media] },
        { ...base, comment_id: "missing", pictures: [original], media_audits: [{ ...media, asset_rel: undefined }] },
        { comment_id: "legacy", pictures: [original], media_audits: [media] }
      ], "time-preview").map(comment => ({ id: comment.id, pictures: comment.pictures }));
    }, { original, gif, media });
    const taskPreview = `/api/jobs/time-preview/assets?path=${encodeURIComponent(asset)}`;
    expect(normalized).toEqual([
      { id: "duplicates", pictures: [gif, taskPreview] }, { id: "invalid", pictures: [taskPreview] },
      { id: "incomplete", pictures: [gif, original] }, { id: "json", pictures: [taskPreview] },
      { id: "missing", pictures: [original] }, { id: "legacy", pictures: [original] }
    ]);
    await page.evaluate(async report => {
      const { mountEvidenceTime } = await import("/tests/evidenceTimeMount.tsx");
      const host = document.createElement("div");
      document.body.replaceChildren(host);
      mountEvidenceTime(host, "/tasks/time-preview/123" + (report ? "?report_version=report&post_ref=post" : ""));
    }, report);
    const evidence = page.locator(".detail-evidence-item");
    const list = page.getByRole("region", { name: "逐条评论审核" });
    for (const container of [evidence, list.getByRole("article").filter({ hasText: "主图评论" })]) {
      const picture = container.getByRole("link", { name: "查看评论图片 1" });
      await expect(picture).toHaveAttribute("href", preview);
      await picture.scrollIntoViewIfNeeded();
      await expect.poll(() => picture.locator("img").evaluate(el => el.naturalWidth)).toBeGreaterThan(0);
      await expect(container).toContainText("HEIC仅审核静态主图");
    }
    await list.getByRole("button", { name: "查看全部 21 条" }).click();
    const drawer = page.getByRole("dialog", { name: "全部评论" });
    await expect(drawer.getByRole("link", { name: "查看评论图片 1" })).toHaveAttribute("href", preview);
    expect(previewRequests).toBeGreaterThan(0);
  });
}

test("comment evidence shows its own pictures, coverage and image failures without borrowing another comment's media", async ({ page, context }, testInfo) => {
  const image = "https://comment-assets.example/evidence.png";
  const missing = "https://comment-assets.example/missing.png";
  await context.route("https://comment-assets.example/**", route => route.request().url() === missing
    ? route.fulfill({ status: 404, body: "" })
    : route.fulfill({ contentType: "image/svg+xml", body: '<svg xmlns="http://www.w3.org/2000/svg" width="240" height="160"><rect width="240" height="160" fill="#dbeafe"/><text x="40" y="85" font-size="24">Comment image</text></svg>' }));
  const comments = [
    { comment_id: "image", nickname: "图片评论用户", content: "相同文字", pictures: [image, missing], coverage_summary: { description: "仅代表审核范围内判断" } },
    { comment_id: "text", nickname: "文字评论用户", content: "相同文字" }
  ];
  const items = [
    { id: "comment:image/finding:one", comment_id: "image", evidence_type: "图片命中", content: "图片内容描述" },
    { id: "comment:text", comment_id: "text", evidence_type: "纯文字命中", content: "相同文字" },
    { id: "comment:absent", comment_id: "absent", evidence_type: "缺失评论命中", content: "相同文字" },
    { id: "comment:image/finding:two", evidence_type: "子证据命中", content: "另一处图片描述" },
    { id: "legacy-ambiguous", evidence_type: "同文旧证据", content: "相同文字" }
  ].map(item => ({ ...item, evidence_risk_level: "high", reason: "测试风险原因" }));
  await page.route("**/api/**", route => route.request().url().includes("/api/audit-results/123")
    ? route.fulfill({ json: { audit_result: { audit_result_id: 123, job_id: "time-preview", title: "评论图片证据", risk_level: "high", comments }, evidence_groups: [{ type: "comment", items }] } })
    : route.fulfill({ status: 404, json: {} }));
  await page.goto("/");
  await page.evaluate(async () => {
    const { mountEvidenceTime } = await import("/tests/evidenceTimeMount.tsx");
    const host = document.createElement("div");
    document.body.replaceChildren(host);
    mountEvidenceTime(host);
  });
  await page.getByRole("tab", { name: /评论/ }).click();
  const card = page.locator(".detail-evidence-item").filter({ hasText: "1. 图片命中" });
  const link = card.getByRole("link", { name: "查看评论图片 1" });
  await expect(link).toHaveAttribute("href", image);
  await expect(link).toHaveAttribute("target", "_blank");
  await link.scrollIntoViewIfNeeded();
  await expect.poll(() => link.locator("img").evaluate(el => el.naturalWidth)).toBeGreaterThan(0);
  await expect(card).toContainText("图片暂不可用");
  await expect(card).toContainText("仅代表审核范围内判断");
  await expect(card).toContainText("图片内容描述");
  await expect(card).toContainText("测试风险原因");
  for (const title of ["纯文字命中", "缺失评论命中", "同文旧证据"]) {
    await expect(page.locator(".detail-evidence-item").filter({ hasText: title }).locator(".detail-comment-pictures")).toHaveCount(0);
  }
  await expect(page.locator(".detail-evidence-item").filter({ hasText: "子证据命中" }).getByRole("link", { name: "查看评论图片 1" })).toHaveAttribute("href", image);
  const openedPage = context.waitForEvent("page");
  await link.click();
  const opened = await openedPage;
  await opened.waitForURL(image);
  await opened.close();
  await card.screenshot({ path: testInfo.outputPath("comment-evidence.png") });
  await page.setViewportSize({ width: 390, height: 844 });
  await link.scrollIntoViewIfNeeded();
  await expect(link).toBeVisible();
  const dimensions = await card.evaluate(el => ({ width: el.clientWidth, scroll: el.scrollWidth }));
  expect(dimensions.scroll).toBeLessThanOrEqual(dimensions.width + 1);
});

test("both comment lists keep image and translation content, hide empty rows, and separate collected and visible totals", async ({ page, context }) => {
  const image = "https://comment-assets.example/photo?crop=0,0";
  const missing = "https://comment-assets.example/missing";
  await context.route("https://comment-assets.example/**", route => route.request().url() === missing
    ? route.fulfill({ status: 404, body: "" })
    : route.fulfill({ contentType: "image/png", body: Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p1sAAAAASUVORK5CYII=", "base64") }));
  const comments = [
    { nickname: "纯图", pictures: image, audit_source: "local_empty", audit_status: "completed", risk_score: 0, risk_level: "none" },
    { nickname: "图文", content: "带图的文字", pictures: [image], audit_status: "completed", risk_score: 35, risk_level: "low" },
    { nickname: "图片失效", pictures: missing, audit_source: "local_empty", audit_status: "completed", risk_score: 0, risk_level: "none" },
    { nickname: "只有译文", translation_zh: "留存的译文", audit_status: "failed" },
    { nickname: "多图", pictures: image + "," + missing, audit_source: "local_empty", audit_status: "completed" },
    { nickname: "隐藏空评论", content: "  ", translation_zh: "\n", pictures: "", audit_status: "completed" },
    { nickname: "隐藏无效链接", pictures: "javascript:void(0)", audit_status: "completed" },
    ...Array.from({ length: 17 }, (_, i) => ({ nickname: "一般评论" + i, content: "正文" + i, audit_status: "failed" }))
  ].map((row, index) => ({ ...row, comment_id: String(index + 1) }));
  await page.route("**/api/**", route => route.request().url().includes("/api/audit-results/123")
    ? route.fulfill({ json: { audit_result: { audit_result_id: 123, job_id: "time-preview", title: "评论展示", comments_count: comments.length, comments }, evidence_groups: [] } })
    : route.fulfill({ status: 404, json: {} }));
  await page.goto("/");
  await page.evaluate(async () => {
    const { mountEvidenceTime } = await import("/tests/evidenceTimeMount.tsx");
    const host = document.createElement("div");
    document.body.replaceChildren(host);
    mountEvidenceTime(host);
  });

  const list = page.getByRole("region", { name: "逐条评论审核" });
  await expect(list).toContainText("已采集 24 条 · 展示 22 条");
  await expect(list.getByRole("article")).toHaveCount(20);
  const picture = list.getByRole("article").filter({ hasText: "纯图" });
  await expect(picture).toContainText("图片未审核");
  await expect(picture).not.toContainText("0分");
  const link = picture.getByRole("link", { name: "查看评论图片 1" });
  await expect(link).toHaveAttribute("href", image);
  await link.scrollIntoViewIfNeeded();
  await expect.poll(() => link.locator("img").evaluate(el => el.naturalWidth)).toBeGreaterThan(0);
  const tab = context.waitForEvent("page");
  await link.click();
  const opened = await tab;
  await opened.waitForURL(image);
  await opened.close();
  const lost = list.getByRole("article").filter({ hasText: "图片失效" });
  await lost.scrollIntoViewIfNeeded();
  await expect(lost).toContainText("图片暂不可用");

  await list.getByRole("button", { name: "查看全部 22 条" }).click();
  const drawer = page.getByRole("dialog", { name: "全部评论" });
  await expect(drawer.getByRole("article")).toHaveCount(22);
  await expect(drawer).not.toContainText("隐藏空评论");
  await expect(drawer).not.toContainText("隐藏无效链接");
  await expect(drawer).not.toContainText("该评论未保存文字内容");
  await expect(drawer).toContainText("留存的译文");
  const mixed = drawer.getByRole("article").filter({ hasText: "带图的文字" });
  await expect(mixed.getByRole("link", { name: "查看评论图片 1" })).toHaveAttribute("href", image);
  await expect(drawer.getByRole("article").filter({ hasText: "纯图" })).toContainText("图片未审核");
  await drawer.getByLabel("按评论风险筛选").selectOption("safe");
  await expect(drawer.getByRole("article")).toHaveCount(0);
});
