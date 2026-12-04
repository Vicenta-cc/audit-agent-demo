import { expect, test, type Page } from "@playwright/test";
import type { AuditResult } from "../src/types/jobs";

async function mount(page: Page, result: AuditResult, report = false) {
  await page.route("**/api/**", route => {
    const url = route.request().url();
    const detailRoute = report ? "/api/report-versions/frozen/posts/post-1/audit-detail" : "/api/audit-results/123";
    if (url.includes(detailRoute)) return route.fulfill({ json: {
      audit_result: { audit_result_id: 123, job_id: "time-preview", title: "原正文与识别分离", risk_level: "none", comments: [], ...result },
      evidence_groups: [], is_historical_config: report
    } });
    return route.fulfill({ status: 404, json: {} });
  });
  await page.goto("/");
  await page.evaluate(async report => {
    const load = (path: string) => import(path);
    const { mountEvidenceTime } = await load("/tests/evidenceTimeMount.tsx");
    const host = document.createElement("div"); document.body.replaceChildren(host);
    mountEvidenceTime(host, report ? "/tasks/time-preview/123?report_version=frozen&post_ref=post-1" : undefined);
  }, report);
}

const sample: AuditResult = {
  video_results: [{ transcript: { text: "完整语音正文，不需要时间轴。", text_zh: "保留已有语音译文。" }, ocr_metrics: { enabled: true }, timeline_frames: [
    { timestamp: 0, ocr_text: "重复的安全文字", ocr_engine: "fixture" },
    { timestamp: 6, ocr_text: "重复的安全文字", ocr_engine: "fixture" },
    { timestamp: 3661, ocr_text: "第三帧原文", ocr_text_zh: "第三帧译文", ocr_engine: "fixture" },
    { timestamp: 3662, ocr_error: "private/provider/error", ocr_engine: "fixture" },
    { timestamp: 3663, ocr_text: "", ocr_engine: "fixture" },
    { ocr_text: "时间缺失的文字" }
  ] }]
};

test("no-risk ASR/OCR previews are adjacent and open separate complete dialogs", async ({ page }, testInfo) => {
  await mount(page, sample);
  const asr = page.locator(".detail-transcript-preview");
  const ocr = page.locator(".detail-ocr-preview");
  await expect(asr).toBeVisible(); await expect(ocr).toBeVisible();
  const a = await asr.boundingBox(), b = await ocr.boundingBox();
  expect(a && b && Math.abs(a.y - b.y) < 2 && a.x < b.x).toBeTruthy();
  await asr.click();
  let dialog = page.getByRole("dialog", { name: "音视频 ASR 原文", exact: true });
  await expect(dialog).toContainText("完整语音正文"); await expect(dialog).toContainText("保留已有语音译文");
  await expect(dialog).not.toContainText("00:00"); await expect(dialog).not.toContainText("原正文与识别分离"); await expect(dialog).not.toContainText("重复的安全文字");
  await page.keyboard.press("Escape"); await expect(asr).toBeFocused();
  await ocr.click();
  dialog = page.getByRole("dialog", { name: "画面 OCR 原文", exact: true });
  await expect(dialog.locator(".detail-ocr-text-row")).toHaveCount(6);
  await expect(dialog.getByText("重复的安全文字", { exact: true })).toHaveCount(2);
  for (const text of ["00:00", "00:06", "01:01:01", "第三帧译文", "时间未知"]) await expect(dialog).toContainText(text);
  await expect(dialog).not.toContainText("完整语音正文"); await expect(dialog).not.toContainText("private/provider/error");
  await expect(dialog.locator("img, video")).toHaveCount(0);
  await page.screenshot({ path: testInfo.outputPath("ocr-independent-dialog.png"), fullPage: true });
  await dialog.getByRole("button", { name: "关闭文字详情" }).click(); await expect(ocr).toBeFocused();
  await page.locator(".detail-content-previews > .detail-content-preview").click();
  dialog = page.getByRole("dialog", { name: "正文原文", exact: true });
  await expect(dialog).toContainText("原正文与识别分离"); await expect(dialog).not.toContainText("完整语音正文");
});

test("disabled historical OCR is not presented as successfully recognized empty text", async ({ page }) => {
  await mount(page, { video_results: [{ transcript: { text: "真实语音" }, ocr_metrics: { enabled: false }, timeline_frames: [
    { timestamp: 0, ocr_text: "", ocr_engine: "qwen" }
  ] }] });
  await page.locator(".detail-ocr-preview").click();
  const dialog = page.getByRole("dialog", { name: "画面 OCR 原文" });
  await expect(dialog).toContainText("未执行");
  await expect(dialog).not.toContainText("未识别到文字");
});

test("image OCR shows every saved record and long literal text without thumbnails", async ({ page }) => {
  const longText = "未经截断的文字".repeat(300) + "末尾完整保留<script>plain</script>";
  await mount(page, { image_analyses: [{ ocr_text: longText }, { ocr_text: "第二张文字" }] });
  await expect(page.locator(".detail-transcript-preview")).toHaveCount(0);
  await page.locator(".detail-ocr-preview").click();
  const dialog = page.getByRole("dialog", { name: "画面 OCR 原文" });
  await expect(dialog).toContainText(longText);
  await expect(dialog).toContainText("图片 1"); await expect(dialog).toContainText("图片 2");
  await expect(dialog.locator("script, img")).toHaveCount(0);
  await page.setViewportSize({ width: 390, height: 844 });
  const box = await dialog.boundingBox(); expect(box!.width).toBeLessThanOrEqual(390);
  const content = dialog.locator(".detail-transcript-body");
  expect(await content.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBeTruthy();
});

test("report detail keeps frozen OCR and never falls back to live result data", async ({ page }) => {
  const liveCalls: string[] = [];
  page.on("request", request => { if (request.url().includes("/api/audit-results")) liveCalls.push(request.url()); });
  await mount(page, { ...sample, report_snapshot_source: true }, true);
  await page.locator(".detail-ocr-preview").click();
  await expect(page.getByRole("dialog", { name: "画面 OCR 原文" })).toContainText("第三帧原文");
  expect(liveCalls).toEqual([]);
});
