import type { MonitoredAccount, RelatedAccount, RiskOutput, TimelineEvent } from "../src/types/focusUsers";
import type { AuditResultDetail } from "../src/types/jobs";

import { accountsWithPreviewLinks, linkSource } from "./focus-link-store";

export * from "../src/services/focusUsers";

const asOf = new Date("2026-11-30T11:30:00+08:00");
const dayMs = 86_400_000;
const timeLabel = (iso: string) => new Date(iso).toLocaleString("sv-SE", { timeZone: "Asia/Shanghai" }).slice(5, 16);
const svgData = (content: string) => `data:image/svg+xml;charset=utf-8,${encodeURIComponent(content)}`;

function avatar(initial: string, background: string, foreground: string) {
  return svgData(`<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" rx="32" fill="${background}"/><text x="32" y="43" text-anchor="middle" font-size="32" font-family="sans-serif" fill="${foreground}">${initial}</text></svg>`);
}

const ticketCover = svgData(`<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 130"><rect width="100" height="130" fill="#d6e8e1"/><g transform="rotate(-7 50 65)"><rect x="14" y="17" width="72" height="96" rx="4" fill="#fffaf1"/><path d="M23 51h54M23 63h32M23 72h43" stroke="#acc4b8" stroke-width="3"/><path d="M15 85h70" stroke="#728b80" stroke-dasharray="4 3"/><text x="22" y="39" font-size="14" font-family="sans-serif" fill="#385c4d">旅行票券</text></g></svg>`);

interface SampleRisk {
  id: number;
  daysAgo: number;
  job: string;
  title: string;
  summary: string;
  rule: string;
  level: "medium" | "high" | "review";
}

interface Profile {
  name: string;
  colors: [string, string];
  topic: string;
  risks: SampleRisk[];
}

const profiles: Profile[] = [
  { name: linkSource.accountName, colors: ["#e5e2f4", "#60598a"], topic: "暑期旅游投诉", risks: [
    { id: linkSource.resultId, daysAgo: 5, job: "scenic", title: "景区双人票使用时段未标明", summary: "宣传图片写明可全天入园，票券细则仅支持下午入园。", rule: "票券适用条件", level: "medium" },
    { id: 61002, daysAgo: 82, job: "summer", title: "亲子团购套餐费用说明不一致", summary: "套餐介绍含儿童票，预订说明另列儿童补票费用。", rule: "价格信息披露", level: "medium" }
  ] },
  { name: "城南慢游", colors: ["#deeae3", "#426753"], topic: "暑期旅游投诉", risks: [
    { id: 62001, daysAgo: 61, job: "summer", title: "周末游退订条件需要补充", summary: "团购页写明支持退订，周末班次的适用条件未列出。", rule: "退订条款", level: "review" }
  ] },
  { name: "西窗手记", colors: ["#f6e7d7", "#8b6343"], topic: "暑期旅游投诉", risks: [] },
  { name: "海岸来信", colors: ["#dceaf1", "#3e677a"], topic: "景区宣传核查", risks: [
    { id: 64001, daysAgo: 9, job: "scenic", title: "海边观景台开放信息待复核", summary: "图文所列开放时间与预约页公告有出入。", rule: "服务信息核对", level: "review" }
  ] },
  { name: "周末小集", colors: ["#f2e2e6", "#844f61"], topic: "直播消费纠纷", risks: [
    { id: 65001, daysAgo: 2, job: "live", title: "直播优惠券门槛说明缺失", summary: "口播使用说明与结算页的最低消费要求不一致。", rule: "促销条件披露", level: "high" }
  ] },
  { name: "山间拾光", colors: ["#e9e7df", "#726c51"], topic: "", risks: [] }
];

const sourceJobs: Record<string, string> = {
  暑期旅游投诉: "demo-job-summer", 景区宣传核查: "demo-job-scenic", 直播消费纠纷: "demo-job-live"
};
const details = new Map<string, AuditResultDetail>();

export const previewAccounts: MonitoredAccount[] = profiles.map((profile, index) => {
  const id = `demo-0${index + 1}`;
  const publicDouyinId = `DEMO100${index + 1}`;
  const sourceJobId = sourceJobs[profile.topic] ?? "";
  const updatedAt = new Date(asOf.getTime() - (index + 1) * 900_000).toISOString();
  const events: TimelineEvent[] = [];
  const riskOutputs: RiskOutput[] = profile.risks.map((risk) => {
    const time = new Date(asOf.getTime() - risk.daysAgo * dayMs).toISOString();
    const riskId = String(risk.id);
    const jobId = "demo-job-" + risk.job;
    const riskScore = { high: 85, medium: 68, review: 48 }[risk.level];
    const coverUrl = risk.id === 61001 ? ticketCover : undefined;
    details.set(riskId, {
      audit_result: {
        id: risk.id, audit_result_id: risk.id, job_id: jobId, content_key: "preview-" + riskId,
        title: risk.title, content_title: risk.title, summary: risk.summary, analyzed_at: time, created_at: time,
        risk_level: risk.level, decision: "review", risk_score: riskScore, risk_basis: risk.summary,
        categories: [risk.rule], primary_risk: risk.rule, cover_url: coverUrl,
        platform: "dy",
        ...(risk.id === linkSource.resultId ? { comments: linkSource.comments, comments_count: linkSource.comments.length } : {}),
        author: { nickname: profile.name, user_unique_id: publicDouyinId }
      },
      evidence_groups: [], is_historical_config: false
    });
    events.push({ id: "risk-" + riskId, timestamp: time, time: timeLabel(time), title: risk.title, description: risk.summary, type: "risk" });
    return { id: riskId, jobId, title: risk.title, summary: risk.summary, level: risk.level, riskScore,
      sourceType: "抖音图文", discoveredAt: timeLabel(time), hitRules: [risk.rule], coverUrl };
  });
  const recent = riskOutputs.filter((_, i) => profile.risks[i].daysAgo <= 30);
  const relatedAccounts: RelatedAccount[] = index === 0 ? [{
    id: "preview-rel-01", name: "海岸来信", platform: "抖音", publicDouyinId: "DEMO1004", secUid: "", profileUrl: "",
    avatarUrl: avatar("海", "#dceaf1", "#3e677a"), sourceCommentId: "preview-comment-01",
    sourceCommentText: "票券页面还有一条入园时段说明。", sourceRiskContent: riskOutputs[0].title,
    sourceAuditResultId: 61001, analysisJobId: "demo-job-scenic", analysisJobName: "景区宣传核查",
    analysisStatus: "completed", updatedAt, updatedAtLabel: timeLabel(updatedAt)
  }] : [];
  const scope = profile.topic ? ["发布内容", "评论区"] : [];
  return {
    id, publicDouyinId, name: profile.name, isDemo: true, sourceJobId,
    sourceAuditResultId: Number(riskOutputs.find((risk) => risk.jobId === sourceJobId)?.id) || null,
    updatedAt, platform: "抖音", secUid: "",
    profileUrl: profile.topic ? `https://www.douyin.com/user/preview-focus-${id}` : "",
    avatarUrl: avatar(profile.name[0], ...profile.colors),
    status: profile.topic ? "completed" : "continuous", monitorScope: scope, timeline: events, relatedAccounts,
    metrics: {
      recentRiskCount: recent.length, riskRangeLabel: "近 30 天", highRiskCount: recent.filter((r) => r.level === "high").length,
      mediumRiskCount: recent.filter((r) => r.level === "medium").length, pendingReviewCount: recent.length,
      relatedAccountCount: relatedAccounts.length, lastSyncTime: timeLabel(updatedAt), lastSyncAgo: `${(index + 1) * 15} 分钟前`,
      currentTaskName: profile.topic || "未关联来源任务", currentTaskStatus: profile.topic ? "completed" : "paused",
      currentTaskStatusLabel: profile.topic ? "分析完成" : "来源待确认"
    },
    latestRisk: recent[0] ?? null, riskOutputs,
    monitoringPlan: {
      lexiconLibraries: profile.topic ? ["消费服务信息"] : [], frequency: profile.topic ? "单次采集" : "未配置",
      strategy: profile.topic ? "文本 + 图文复核" : "未配置", referencePlan: profile.topic || "未引用审核方案",
      taskStatus: profile.topic ? "分析完成" : "来源待确认", taskStatusTone: profile.topic ? "blue" : "gray",
      scope, riskTypes: [...new Set(profile.risks.map((risk) => risk.rule))],
      autoBackfillRule: profile.topic ? "已完成本次调查复核" : "未关联来源任务"
    }
  };
});

export async function fetchMonitoredAccounts(_options: { demoMode: boolean }): Promise<MonitoredAccount[]> {
  return accountsWithPreviewLinks(previewAccounts);
}

export function previewAuditDetail(id: string): AuditResultDetail | undefined {
  return details.get(id);
}
