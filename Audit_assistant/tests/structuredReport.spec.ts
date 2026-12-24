import { readFileSync } from "node:fs";
import { expect, test } from "@playwright/test";
import { resolvePublishedReportVersion } from "../src/features/investigation/reportRoute";
import {
  fetchReportAccountDetail,
  fetchReportAccounts,
  fetchReportAppendix,
  fetchReportFindingEvidence,
  fetchReportPostDetail,
  fetchReportPresentation
} from "../src/services/reports";

const version = "report-version:8c355a5ba03f45619795813af83ac669";

test.beforeEach(() => {
  Object.defineProperty(globalThis, "window", {
    configurable: true,
    value: {
      XHS_AUDIT_API_BASE: "http://api.test",
      location: { origin: "http://ui.test" }
    }
  });
});

test("an explicit stable ReportVersion resolves without creating report state", async () => {
  let fetched = false;
  globalThis.fetch = async () => {
    fetched = true;
    throw new Error("unexpected request");
  };

  await expect(resolvePublishedReportVersion("investigation-1", version)).resolves.toBe(version);
  await expect(resolvePublishedReportVersion("investigation-1", "legacy-version-1"))
    .rejects.toThrow("报告引用无效");
  expect(fetched).toBe(false);
});

test("presentation details and appendix use only encoded stable refs", async () => {
  const requestUrls: string[] = [];
  globalThis.fetch = async (input) => {
    requestUrls.push(String(input));
    return new Response(JSON.stringify({}), {
      status: 200,
      headers: { "Content-Type": "application/json" }
    });
  };

  await fetchReportPresentation(version);
  await fetchReportAccounts(version, {
    filter: "cross_investigation_commenter",
    search: "账号 一",
    sort: "comment_count",
    limit: 20,
    cursor: "account-entry:20"
  });
  await fetchReportAccountDetail(version, "account-entry:目标/一");
  await fetchReportPostDetail(version, "post:代表/一");
  await fetchReportFindingEvidence(version, "investigation-finding:一");
  await fetchReportAppendix(version, {
    view: "posts",
    finding_ref: "investigation-finding:一",
    limit: 50,
    cursor: "post:50"
  });

  const root = `http://api.test/api/report-versions/${encodeURIComponent(version)}`;
  expect(requestUrls).toEqual([
    `${root}/presentation-projection`,
    `${root}/accounts?filter=cross_investigation_commenter&search=%E8%B4%A6%E5%8F%B7+%E4%B8%80&sort=comment_count&limit=20&cursor=account-entry%3A20`,
    `${root}/accounts/${encodeURIComponent("account-entry:目标/一")}`,
    `${root}/posts/${encodeURIComponent("post:代表/一")}`,
    `${root}/findings/${encodeURIComponent("investigation-finding:一")}/evidence`,
    `${root}/appendix?view=posts&finding_ref=investigation-finding%3A%E4%B8%80&limit=50&cursor=post%3A50`
  ]);
});

test("appendix header uses one compact count instead of duplicate statistics", () => {
  const appendixPage = readFileSync(
    new URL("../src/features/investigation/InvestigationEvidenceAppendixPage.tsx", import.meta.url),
    "utf8"
  );

  expect(appendixPage).not.toContain("当前记录");
  expect(appendixPage).not.toContain("<dt>报告帖子</dt>");
  expect(appendixPage).toContain('className="r31-appendix-header-summary"');
});

test("formal report frontend keeps the revised public contract", () => {
  const reportPage = readFileSync(
    new URL("../src/features/investigation/InvestigationReportPage.tsx", import.meta.url),
    "utf8"
  );
  const appendixPage = readFileSync(
    new URL("../src/features/investigation/InvestigationEvidenceAppendixPage.tsx", import.meta.url),
    "utf8"
  );
  const reportTypes = readFileSync(
    new URL("../src/types/reports.ts", import.meta.url),
    "utf8"
  );
  const publicFrontend = `${reportPage}\n${appendixPage}\n${reportTypes}`;

  expect(publicFrontend).not.toContain("account_corpus_revision");
  expect(reportPage).not.toMatch(/\bclaims?\b/i);
  expect(reportPage).toContain("report.ordered_sections.map");
  expect(reportPage).toContain("已完成独立审核评论");
  expect(reportPage).toContain("评论自身风险");
  expect(reportPage).toContain("report.investigation_summary.paragraphs");
  expect(reportPage).toContain("section.presentation_paragraphs || section.paragraphs");
  expect(reportPage).not.toContain("statistics.risk_distribution.risk_bars.map");
  expect(reportPage).not.toContain("ethnic-report-risk-chart r31-risk-distribution");
  expect(reportPage).toContain("statistics.risk_level.high");
  expect(reportPage).not.toContain("canonical FrozenSnapshot");
  expect(reportPage).not.toContain("当前发布报告未提供结构化资料范围");
  expect(reportPage).not.toContain("原始评论");
  expect(reportPage).toContain("accounts.cross_investigation_commenters");
  expect(reportPage).toContain("accounts.risk_commenters");
  expect(reportPage).toContain('onOpenAccountIndex("cross_investigation_commenter")');
  expect(reportPage).toContain('onOpenAccountIndex("risk_commenter")');
  expect(reportPage).not.toContain("active_comment_entries");
  expect(reportPage).toContain("basis_label");
  expect(reportPage).toContain("评论账号索引");
  expect(reportPage).toContain("返回评论账号索引");
  expect(reportPage).toContain("搜索账号显示名");
  expect(reportPage).toContain("相关调查分布");
  expect(reportPage).toContain("活跃情况");
  expect(reportPage).toContain("next_cursor");
  expect(reportPage).toContain("total_count");
  expect(reportPage).not.toContain("按调查任务分布");
  expect(reportPage).not.toContain("TOP 5");
  expect(reportPage).toContain('label: "风险帖子"');
  expect(reportPage).not.toContain("风险或复审帖子");
  // M3_REPORT_COMPLETION_20260909 explicitly added separate review statistics.
  expect(reportPage).toContain("statistics.decision.review");
  expect(reportPage).not.toContain("需人工核验");
  expect(reportPage).toContain('review: "复审"');
  expect(reportPage).not.toContain("history_activity");
  expect(reportPage).not.toContain("当前发布报告不包含历史活动");
  expect(reportPage).not.toContain("roleLabel");
  expect(reportPage).not.toContain("评论者");
  expect(reportPage).not.toContain("发布者");
  expect(reportPage).not.toContain(".reduce(");
  expect(reportPage).not.toContain("new Set");
  expect(reportPage).not.toContain("nickname");
  expect(publicFrontend).not.toContain("risk_post_count");
  expect(publicFrontend).not.toContain("report_session_id");
  expect(publicFrontend).not.toContain("internal_account");
  expect(appendixPage).not.toContain("reportSources");
  expect(appendixPage).not.toContain("fetchAuditResults");
  expect(appendixPage).toContain("finding_ref: findingRef");
});

test("published report renders pass, review and reject as separate server counts", async ({page}) => {
  await page.route("**/api/auth/config", route => route.fulfill({json:{enabled:false}}));
  await page.route("**/api/report-versions/*/presentation-projection", route => route.fulfill({json:{
    schema_version:"r31-report-presentation/v1",
    report_metadata:{title:"审核结果验收",source_name:"测试调查",status:"published",published_at:"2026-09-20T00:00:00Z",platform:{status:"available",label:"抖音"},scope:{status:"unavailable"}},
    investigation_summary:{status:"available",paragraphs:[]},
    statistics:{canonical_posts:9,independently_reviewed_comments:11,comment_own_risk:2,
      decision:{pass:5,review:3,reject:1},risk_level:{high:1,medium:2,low:1,none:5},evidence:{direct:1,indirect:2,counter:0}},
    ordered_sections:[{section_ref:"audit-counts",section_number:"1",title:"审核统计",presentation_kind:"audit_risk_statistics",paragraphs:[]},
      {section_ref:"account-counts",section_number:"2",title:"账号概览",presentation_kind:"account_activity_overview",paragraphs:[]}],
    accounts:{status:"available",target_entries:[],post_author_entries:[],coverage:{post_author_account_count:0,comment_author_account_count:0,distinct_account_count:0}}
  }}));
  await page.goto(`/investigation/acceptance/report?report=${encodeURIComponent(version)}`);
  await expect(page.getByRole("heading",{name:"审核结果验收",exact:true})).toBeVisible();
  // Missing/partial author identities must not reduce the authoritative post total.
  await expect(page.locator(".r31-account-coverage .r31-stat-item").filter({hasText:"发布帖子"}).locator("dd")).toHaveText("9");
  const decisions=page.getByRole("row").filter({hasText:"审核决定"});
  await expect(decisions.getByRole("cell",{name:"通过 5",exact:true})).toBeVisible();
  await expect(decisions.getByRole("cell",{name:"复审 3",exact:true})).toBeVisible();
  await expect(decisions.getByRole("cell",{name:"拒绝 1",exact:true})).toBeVisible();
  await expect(page.getByRole("row").filter({hasText:"评论审核"})).toContainText("已完成独立审核评论 11");
  await expect(page.getByRole("row").filter({hasText:"评论审核"})).toContainText("评论自身风险 2");
});

test("current report shows five commenters and opens the full paged commenter drawer", async ({page}) => {
  const entries = Array.from({length:25}, (_,i) => ({
    entry_ref:`account:${i}`, display_name:`评论账号${i+1}`, roles:["comment_author"], is_target_account:false,
    statistics:{comment_count:30-i,risk_comment_count:i<6?2:0,commented_post_count:1,commented_post_author_count:1}
  }));
  await page.route("**/api/auth/config", route => route.fulfill({json:{enabled:false}}));
  await page.route("**/api/report-versions/*/presentation-projection", route => route.fulfill({json:{
    schema_version:"r31-report-presentation/v1",
    report_metadata:{title:"评论账号验收",template_kind:"unified_audit",source_name:"测试调查",status:"published",published_at:"2026-09-20T00:00:00Z",platform:{status:"available",label:"抖音"},scope:{status:"unavailable"}},
    investigation_summary:{status:"available",paragraphs:[]},statistics:{canonical_posts:1},
    ordered_sections:[{section_ref:"accounts",section_number:"5",title:"账号关联分析",presentation_kind:"account_activity_overview",paragraphs:[]}],
    accounts:{status:"available",target_entries:[],post_author_entries:[],comment_author_entries:entries,
      coverage:{post_author_account_count:0,comment_author_account_count:25,distinct_account_count:25}}
  }}));
  const requests:URL[]=[];
  await page.route("**/api/report-versions/*/accounts?*", route => {
    const url=new URL(route.request().url());requests.push(url);
    const search=url.searchParams.get("search");const next=url.searchParams.get("cursor");
    const list=search?entries.filter(e=>e.display_name===search):next?entries.slice(20):entries.slice(0,20);
    return route.fulfill({json:{status:"available",filter:"comment_author",entries:list,total_count:search?list.length:25,
      has_more:!search&&!next,next_cursor:!search&&!next?"account:19":null,filter_counts:{},sort:url.searchParams.get("sort")}});
  });
  await page.goto(`/investigation/acceptance/report?report=${encodeURIComponent(version)}`);
  const panel=page.locator(".r31-current-commenters");
  await expect(panel.locator(".r31-account-table-row")).toHaveCount(5);
  await expect(panel.getByText("评论账号6",{exact:true})).toHaveCount(0);
  await panel.getByRole("button",{name:"查看全部评论账号（25）"}).click();
  const drawer=page.getByRole("dialog",{name:"评论账号索引",exact:true});
  await expect(drawer.locator(".r31-account-table-row")).toHaveCount(20);
  expect(requests[0].searchParams.get("filter")).toBe("comment_author");
  expect(requests[0].searchParams.get("sort")).toBe("risk_comment_count");
  await expect(drawer.getByRole("columnheader",{name:"评论对象",exact:true})).toBeVisible();
  await expect(drawer.getByRole("group",{name:"评论账号筛选"})).toHaveCount(0);
  await drawer.getByRole("button",{name:"下一页"}).click();
  await expect(drawer.locator(".r31-account-table-row")).toHaveCount(5);
  await expect(drawer.getByText("评论账号25",{exact:true})).toBeVisible();
  await drawer.getByRole("button",{name:"上一页"}).click();
  await expect(drawer.locator(".r31-account-table-row")).toHaveCount(20);
  await drawer.getByRole("searchbox",{name:"搜索账号显示名"}).fill("评论账号25");
  await expect(drawer.locator(".r31-account-table-row")).toHaveCount(1);
  await drawer.getByRole("combobox",{name:"账号排序方式"}).selectOption("comment_count");
  await expect.poll(()=>requests.at(-1)?.searchParams.get("sort")).toBe("comment_count");
  await page.keyboard.press("Escape");
  await expect(drawer).toHaveCount(0);
  await expect(panel.locator(".r31-account-table-row")).toHaveCount(5);
});

test("a published report distinguishes pending manual review from a zero risk verdict", async ({ page }) => {
  const post = {
    post_ref: "post-001", title: "待复核作品", risk_level: "unknown", decision: "review",
    pending_manual_review: true, audit_gap_stages: ["整帖汇总审核"], audit_summary: "供应商拦截",
    author_display_name: "", content_summary: "", direct_evidence: []
  };
  await page.route("**/api/auth/config", route => route.fulfill({ json: { enabled: false } }));
  await page.route("**/api/report-versions/*/presentation-projection", route => route.fulfill({ json: {
    report_metadata: { title: "待复核报告", source_name: "测试调查", status: "published", platform: { status: "available", label: "抖音" } },
    statistics: { collected_posts: 10, risk_assessed_posts: 0, pending_manual_review_posts: 10 },
    ordered_sections: [{ section_ref: "pending", section_number: "4", title: "待人工复核", presentation_kind: "pending_post_analysis", group_posts: [post], paragraphs: [] }]
  } }));
  await page.route("**/posts/post-001", route => route.fulfill({ json: post }));
  await page.goto(`/investigation/acceptance/report?report=${encodeURIComponent(version)}`);
  const cover = page.locator(".r31-report-cover");
  for (const [label, value] of [["已采集", "10 条"], ["已判定风险等级", "0 条"], ["风险未定、待人工复核", "10 条"]]) {
    await expect(cover.locator("dl div").filter({ has: page.getByText(label, { exact: true }) }).locator("dd")).toHaveText(value);
  }
  await expect(page.locator(".r31-post-row .r31-risk-tag")).toHaveText("风险未定");
  await page.getByRole("button", { name: "查看帖子详情" }).click();
  await expect(page.getByText("待人工复核 · 风险未定", { exact: true })).toBeVisible();
  await expect(page.getByText("未完成环节：整帖汇总审核")).toBeVisible();
});

test("a known risk keeps its grade and attachment gap in the report drawer", async ({ page }) => {
  const post = {
    post_ref: "post-001", title: "部分完成作品", risk_level: "high", decision: "review",
    audit_completion_status: "partial", manual_review_required: true,
    audit_gap_stages: ["评论图片及动图审核"], audit_summary: "已确认文字风险，附件未完成。",
    audit_gap_details: [{ stage: "评论图片及动图审核", reason: "图片解码失败", comment_id: "c1", resource_id: "r1" }],
    author_display_name: "", content_summary: "", direct_evidence: []
  };
  await page.route("**/api/auth/config", route => route.fulfill({ json: { enabled: false } }));
  await page.route("**/api/report-versions/*/presentation-projection", route => route.fulfill({ json: {
    report_metadata: { title: "部分完成报告", source_name: "测试调查", status: "published", platform: { status: "available", label: "抖音" } },
    statistics: { collected_posts: 1, risk_assessed_posts: 1, pending_manual_review_posts: 0 },
    ordered_sections: [{ section_ref: "risk", section_number: "4", title: "风险作品", presentation_kind: "risk_post_analysis", group_posts: [post], paragraphs: [] }]
  } }));
  await page.route("**/posts/post-001", route => route.fulfill({ json: post }));
  await page.goto(`/investigation/acceptance/report?report=${encodeURIComponent(version)}`);
  await expect(page.locator(".r31-post-row .r31-risk-tag")).toHaveText("高风险");
  await page.getByRole("button", { name: "查看帖子详情" }).click();
  await expect(page.getByText("部分完成：以上风险依据来自已完成的审核，未完成部分仍需人工复核。")).toBeVisible();
  await expect(page.getByText("评论图片及动图审核：图片解码失败（评论 c1，附件 r1）", { exact: true })).toBeVisible();
});
