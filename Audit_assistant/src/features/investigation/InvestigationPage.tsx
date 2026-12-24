import { useUploadComposer } from "./useUploadComposer";
import { applyWorkspaceRun } from "./workspaceRunMessages";
import { InvestigationAccountTools } from "./InvestigationAccountTools";
import { useState, useEffect, useRef, useCallback } from "react";
import { useApplicationAuth } from "../auth/AuthBoundary";
import { ArrowLeft, Menu } from "lucide-react";
import { useLocation, useNavigate, useMatch, Outlet } from "react-router-dom";
import type {
  InvestigationSession,
  PlatformCode,
  AgentExecutionPhase,
  ReportSummary,
  GroundingItem
} from "../../types/investigation";
import { initialSessions, mockAuditRuleSets, platformOptionsList } from "../../mocks/investigationMocks";
import {
  fetchHistoricalReportWorkspaces,
  resumeHistoricalReportTurn,
  sendHistoricalReportTurn,
  waitForHistoricalReportTurn
} from "../../services/historicalReports";
import {
  confirmAndQueueInvestigation,
  generateInvestigationConfirmationPreview,
  getConfirmationPreview,
  getInvestigationDraft,
  getInvestigationRun,
  getInvestigationWorkspacePublishedReport,
  getInvestigationWorkspaceState,
  listInvestigationWorkspaces,
  resumeInvestigationCreationTurn,
  saveInvestigationDraftLexicon,
  sendInvestigationCreationTurn,
  updateInvestigationDraft,
  updateInvestigationRelevanceScope,
  sendInvestigationWorkspaceReportTurn,
  resumeInvestigationWorkspaceReportTurn,
  waitForInvestigationWorkspaceReportTurn,
  waitForInvestigationCreationTurn
} from "../../services/investigationCreation";
import type { DraftLexiconContent, InvestigationWorkspaceSession, PublicInvestigationDraft } from "../../types/investigationCreation";
import { ApiError } from "../../services/apiClient";
import { deleteInvestigationWorkspace } from "../../services/investigations";
import { fetchPublishedReportVersion, fetchPublishedReportVersions } from "../../services/reports";
import { InvestigationSidebar, type SubViewType } from "./InvestigationSidebar";
import { TaskSettingsPage } from "./TaskSettingsPage";
import { InvestigationCenterArea } from "./InvestigationCenterArea";
import { DeleteSessionDialog } from "./DeleteSessionDialog";
import { InvestigationContextDrawer, type DrawerType } from "./InvestigationContextDrawer";
import { createProfileInvestigation, initialTargetPrompt, type ProfileInvestigationTarget } from "../../services/investigationCreation";
import { KnowledgeCenterPage } from "../../pages/KnowledgeCenterPage";
import { FocusUsersPage } from "../focus-users/FocusUsersPage";
import { CrawlerAccountsPage } from "../crawler-accounts/CrawlerAccountsPage";
import { buildPublishedReportSummary } from "./publishedReportSession";
import { buildHistoricalReportSession } from "./historicalReportWorkspace";
import {
  clearHistoricalPendingTurn,
  storeHistoricalPendingTurn
} from "./historicalReportPending";
import { mapInvestigationRunState, shouldPollInvestigationRun } from "./investigationRunState";
import { buildConfirmationIdempotencyKey, isTaskAdmissionRejection } from "./confirmationView";
import { projectLexiconSearchTerms } from "./lexiconDraft";
import {
  activityTimelineMessage,
  activityTimelineMessages,
  insertActivityTimelineBeforeLatestAssistant,
  mergeInvestigationActivityEvent
} from "./investigationActivity";
import {
  applyInvestigationAnswerReset,
  mergeInvestigationAnswerDelta
} from "./investigationAnswer";
import {
  buildNewInvestigationWorkspaceSession,
  buildWorkspaceRecoveryErrorSession,
  presentCreationAssistantContent,
  restoreInvestigationWorkspace
} from "./workspaceRecovery";
import {
  formatSessionTimestamp,
  latestSessionTimestamp,
  sortInvestigationSessions
} from "./sessionOrdering";

interface InvestigationPageProps {
  initialSubView?: SubViewType;
}

interface InvestigationRouteState {
  restoreAnalysisProgress?: {
    recordCount: number;
    investigationTitle?: string;
  };
  restoreInvestigationState?: {
    activeSessionId?: string;
    activeSubView?: SubViewType;
  };
  restoreScrollTop?: number;
}

const GAMBLING_REPORT_DEMO_TASK_ID = "2272c3692807";

function createClientMessageId(sessionId: string) {
  const nonce = typeof window.crypto?.randomUUID === "function"
    ? window.crypto.randomUUID()
    : `${Date.now()}-${Math.random().toString(16).slice(2)}`;
  return `audit-assistant:${sessionId}:${nonce}`;
}

function createInitialSessions() {
  return [...initialSessions].sort((left, right) => (
    left.id === "session-ethnic-relations" ? -1 : right.id === "session-ethnic-relations" ? 1 : 0
  ));
}

function isEthnicRelationsSession(session: InvestigationSession) {
  return session.id === "session-ethnic-relations"
    || session.title.includes("维汉民族关系")
    || session.draft.subject.includes("维汉民族关系");
}

function normalizeInquiry(value: string) {
  return value
    .toLowerCase()
    .replace(/[\s，。！？、；：,.!?;:'"“”‘’（）()《》【】\[\]]/g, "");
}

function includesAny(value: string, keywords: string[]) {
  return keywords.some((keyword) => value.includes(keyword));
}

const ethnicRelationsGrounding: Record<string, GroundingItem> = {
  dataset: {
    id: "dataset-overview",
    label: "统计口径",
    tone: "neutral",
    title: "四个重点对象的历史研判数据",
    meta: "抖音 · 已保存内容、评论及最终审核结果",
    summary: "统计基于四个重点对象的 667 条内容及其评论数据，所有数量均来自当前专项报告的数据表。",
    facts: [
      { label: "重点对象", value: "4 个" },
      { label: "内容", value: "667 条" },
      { label: "评论", value: "18,731 条" },
      { label: "互动账号", value: "7,450 个" }
    ],
    reportSectionId: "report-data"
  },
  riskSummary: {
    id: "risk-summary",
    label: "审核结果",
    tone: "risk",
    title: "风险等级分布",
    meta: "667 条最终审核结果 · 风险内容占比 3.9%",
    summary: "26 条风险内容主要由评论区触发，高中风险集中在人身攻击、低俗辱骂、性羞辱、民族刻板印象和地域攻击。",
    facts: [
      { label: "无风险", value: "641 条" },
      { label: "高风险", value: "4 条" },
      { label: "中风险", value: "7 条" },
      { label: "低风险", value: "15 条" }
    ],
    reportSectionId: "report-data"
  },
  sharedAudience: {
    id: "shared-audience",
    label: "关系统计",
    tone: "clue",
    title: "跨对象互动更符合共同受众特征",
    meta: "评论账号交叉统计 · 7,450 个去重互动账号",
    summary: "风险评论账号没有跨对象出现，因此共同评论行为本身不足以支撑关联网络或协同传播结论。",
    facts: [
      { label: "跨两个及以上对象", value: "131 个账号" },
      { label: "跨三个对象", value: "1 个账号" },
      { label: "跨全部四个对象", value: "0 个账号" },
      { label: "风险账号跨对象", value: "0 个账号" }
    ],
    reportEvidenceId: "shared-audience"
  },
  redFlowerComments: {
    id: "red-flower-comments",
    label: "代表性评论",
    tone: "clue",
    title: "账号“🌺🌹红花🌹🌺”的代表性评论",
    meta: "覆盖 3 个重点对象 · 共 56 条评论",
    summary: "风险评论账号没有跨对象出现，因此共同评论行为本身不足以支撑关联网络或协同传播结论。",
    hideOverviewInChat: true,
    commentSamples: [
      {
        subject: "我的心好累",
        time: "2026-05-22",
        content: "ئۈرۈك تۈكلۈك ئۈرۈك دەيمىز [呲牙][呲牙]",
        translation: "我们叫它毛杏 [呲牙][呲牙]",
        riskLabel: "无风险"
      },
      {
        subject: "麦热依姆古丽",
        time: "2026-02-03",
        content: "مەن تونۇيمەن ئوبدان قىز بالا ئۇ [呲牙][呲牙][呲牙][呲牙]",
        translation: "我认识她，是个好女孩 [呲牙][呲牙][呲牙][呲牙]",
        riskLabel: "无风险"
      },
      {
        subject: "麦热依姆古丽",
        time: "2026-02-03",
        content: "ئوخشايدىكەن سىلەر بىر جۈپ قوشماق لا 😊😊😊",
        translation: "你们真像一对璧人 😊😊😊",
        riskLabel: "无风险"
      },
      {
        subject: "石榴红缘",
        time: "2025-12-09",
        content: "[咖啡][咖啡][咖啡][赞][赞][赞][玫瑰][玫瑰][玫瑰]",
        riskLabel: "无风险"
      }
    ],
    reportEvidenceId: "shared-audience"
  },
  objectComparison: {
    id: "object-comparison",
    label: "对象对比",
    tone: "warning",
    title: "四个重点对象的风险内容分布",
    meta: "内容、评论及最终风险结果交叉统计",
    summary: "“我的心好累”风险内容数量最多，但两个高风险对象的主要风险均来自评论区，不能直接等同于博主本人立场。",
    facts: [
      { label: "我的心好累", value: "201 条内容 · 13 条风险" },
      { label: "麦热依姆古丽", value: "304 条内容 · 12 条风险" },
      { label: "石榴红缘", value: "105 条内容 · 0 条风险" },
      { label: "萨娅", value: "57 条内容 · 1 条低风险" }
    ],
    reportSectionId: "report-data"
  },
  commentAttacks: {
    id: "comment-attacks",
    label: "代表性高风险证据",
    tone: "risk",
    title: "日常内容下聚集人身攻击与性羞辱评论",
    meta: "我的心好累 · 228 条评论中命中 8 条",
    summary: "风险集中在评论区，原帖发布者正文未表达相应风险。",
    quote: "ساراڭ ساراڭ ساراڭ ساراڭ ساراڭ ساراڭ",
    translation: "疯子、疯子、疯子、疯子、疯子、疯子。",
    reportEvidenceId: "comment-attacks"
  },
  ethnicStereotype: {
    id: "ethnic-stereotype",
    label: "代表性中风险证据",
    tone: "warning",
    title: "生育话题评论泛化至民族群体",
    meta: "麦热依姆古丽 · 维吾尔语评论及译文 · 47 条评论",
    summary: "评论从个人生育经历推及其他跨民族婚姻女性，形成以民族身份解释生育结果的刻板关联。",
    quote: "بۇ خەنزۇلارغا تەگكەن باشقا ئاياللارنىمۇ ئاڭلاۋاتىمەن كۆرۈۋاتىمەن ...",
    translation: "译文节选：其他嫁给汉族的女人也生不出孩子，我在网上看到、听到。",
    reportEvidenceId: "ethnic-stereotype"
  },
  regionalAttack: {
    id: "regional-attack",
    label: "代表性中风险证据",
    tone: "warning",
    title: "婚介服务视频下出现地域攻击",
    meta: "麦热依姆古丽 · 维吾尔语评论及译文 · 18 条评论",
    summary: "评论以发布者的地域流动身份为攻击基础，使用污染城市等贬损性表达。",
    quote: "نېمىشقا كەلگەنسىز بۇ خوتەنگە شەھىرىنى بۇلغىغىلى كەلدىڭىزمۇ",
    translation: "你来和田干嘛？是来把这座城市搞得乌烟瘴气的吗？",
    reportEvidenceId: "regional-attack"
  },
  normalWedding: {
    id: "normal-wedding",
    label: "无风险样本",
    tone: "safe",
    title: "河南小伙与新疆古丽婚礼记录",
    meta: "石榴红缘 · 视频及评论 · 380 条评论",
    summary: "内容记录婚礼现场，评论以祝福和婚俗讨论为主，未出现排斥通婚或民族贬损。",
    quote: "河南小伙子跟新疆阿克苏古丽结婚了。",
    reportEvidenceId: "normal-wedding"
  },
  charityContent: {
    id: "charity-content",
    label: "无风险样本",
    tone: "safe",
    title: "为暴雨受灾家庭征集资助线索",
    meta: "麦热依姆古丽 · 视频及评论 · 335 条评论",
    summary: "内容目的为灾后互助，评论区整体为祝福、点赞和求助反馈，未发现民族排斥或人身攻击。",
    reportEvidenceId: "charity-content"
  },
  suspectedRelation: {
    id: "suspected-relation",
    label: "待核验关系线索",
    tone: "clue",
    title: "“维汉胡胡~招红娘”高频互动线索",
    meta: "麦热依姆古丽相关数据 · 1 条发布记录 · 187 条评论活动",
    summary: "账号资料与互动内容呈现一定关系线索，但不足以确认现实身份关系，只能列为疑似关联、待核验。",
    reportEvidenceId: "shared-audience"
  }
};

function groundedReply(
  content: string,
  evidenceKeys: string[],
  groundingMode: "compact" | "expanded" = "expanded"
) {
  return {
    content,
    groundingItems: evidenceKeys.map((key) => ethnicRelationsGrounding[key]).filter(Boolean),
    groundingMode
  };
}

function buildEthnicRelationsReply(inquiry: string) {
  const normalized = normalizeInquiry(inquiry);

  if (includesAny(normalized, [
    "三句话", "三句", "总结", "概括", "核心结论", "主要结论", "重要结论",
    "最重要", "简要说", "简单说", "领导汇报"
  ])) {
    return groundedReply(
      "1. 本次共研判 667 条内容，其中 641 条未发现风险，正常婚恋、家庭生活与互助内容是样本主体。\n2. 发现 26 条风险内容，包括 4 条高风险、7 条中风险和 15 条低风险，风险主要由评论区的人身攻击、低俗辱骂、民族刻板印象和地域攻击触发。\n3. 7,450 个互动账号中有 131 个跨对象评论，但现有风险评论账号均未跨对象出现，当前证据不足以认定存在组织化关联或协同传播。",
      ["dataset", "riskSummary", "sharedAudience"],
      "compact"
    );
  }

  if (includesAny(normalized, [
    "共同评论", "共同账号", "跨对象账号", "跨对象互动", "同时互动", "同时评论",
    "都评论过", "多个重点对象", "交叉互动", "共同受众", "评论过几个人",
    "跨用户", "跨账号", "跨博主", "几个重点对象", "几个博主"
  ])) {
    return groundedReply(
      "四个重点对象下共有 7,450 个去重互动账号，其中 131 个账号曾跨至少两个对象评论。账号“🌺🌹红花🌹🌺”的互动范围较广，涉及 3 个重点对象，共留下 56 条评论；当前未发现其评论包含明确风险内容，因此应识别为高频共同受众，不能直接认定为关联或协同账号。",
      ["sharedAudience"]
    );
  }

  const asksForAccountPenetration = includesAny(normalized, [
    "红花", "穿透这个账号", "穿透该账号", "穿透这个用户", "穿透该用户",
    "这个账号还在哪", "该账号还在哪", "这个用户还在哪", "该用户还在哪",
    "互动时间线", "所有评论", "全部评论", "用户穿透", "账号穿透", "往下查这个人"
  ]) || (
    normalized.includes("穿透")
    && includesAny(normalized, ["账号", "用户", "这个", "该", "他", "她"])
  );

  if (asksForAccountPenetration) {
    return groundedReply(
      "已穿透账号“🌺🌹红花🌹🌺”：现有记录覆盖 3 个重点对象、共 56 条评论，互动表现为持续关注同类婚恋与家庭内容。当前评论中未发现民族攻击、侮辱歧视或煽动对立表达，也未发现其与风险评论账号形成稳定互动链路。综合判断为“高频共同受众”，不标记为风险或关联账号。",
      ["redFlowerComments"]
    );
  }

  if (includesAny(normalized, [
    "为什么没有把他判", "为什么没把他判", "为什么没有把它判", "为什么没把它判",
    "为什么没有判为风险", "为什么没判为风险",
    "为什么不算风险账号", "为什么不是风险账号", "为何不是风险账号", "为什么未判风险"
  ])) {
    return groundedReply(
      "没有将该账号判为风险账号，主要因为其 56 条评论中未发现明确的民族攻击、侮辱歧视或煽动对立表达，也未与风险评论账号形成稳定互动链路。跨 3 个对象高频互动只能说明共同兴趣和受众重叠，不能单独作为风险或关联认定依据。",
      ["sharedAudience"],
      "compact"
    );
  }

  if (
    normalized.includes("招红娘")
    || (normalized.includes("麦热依姆古丽") && includesAny(normalized, ["关联", "周边", "关系", "穿透"]))
  ) {
    return groundedReply(
      "麦热依姆古丽相关数据中，“维汉胡胡~招红娘”存在 1 条独立发布记录及 187 条评论活动，账号资料和互动内容呈现一定关系线索。但当前证据不足以确认现实身份关系，建议标记为“疑似关联、待核验”，不能直接认定为关联账号。",
      ["suspectedRelation"]
    );
  }

  if (includesAny(normalized, [
    "协同", "组织化", "关联网络", "关联关系", "是否关联", "有关系吗", "串联", "抱团"
  ])) {
    return groundedReply(
      "当前不能认定存在组织化关联。虽然发现 131 个跨对象互动账号，但现有风险评论账号均未跨对象出现，共同账号的发言也未呈现稳定的相似话术、同步时间或统一指向。现阶段更符合共同受众特征，关联结论需要更多账号身份、时间序列和传播路径证据支持。",
      ["sharedAudience"],
      "compact"
    );
  }

  if (includesAny(normalized, [
    "哪个对象", "哪个重点对象", "那个对象", "哪一个对象", "谁风险最高", "风险最高",
    "风险最突出", "风险突出", "四个对象", "重点对象对比", "对象对比", "分别怎么样"
  ])) {
    return groundedReply(
      "按风险内容数量看，“我的心好累”共 13 条风险内容，为四个对象中最多；麦热依姆古丽为 12 条，萨娅为 1 条低风险内容，石榴红缘暂未发现风险内容。“我的心好累”和麦热依姆古丽各有 2 条高风险内容，但相关高风险主要来自评论区，不能直接等同于博主本人存在高风险。",
      ["objectComparison", "commentAttacks"]
    );
  }

  if (includesAny(normalized, [
    "人工复核", "需要复核", "复核内容", "风险内容", "高风险", "中风险", "风险线索", "危险内容"
  ])) {
    return groundedReply(
      "建议优先复核 11 条高中风险内容，其中高风险 4 条、中风险 7 条；其余 15 条低风险内容可作为补充核验。复核重点应放在评论原文与译文、上下文是否完整、攻击对象是否明确，以及风险表达是否属于单次情绪宣泄。",
      ["commentAttacks", "ethnicStereotype", "regionalAttack"]
    );
  }

  if (includesAny(normalized, [
    "依据", "证据", "为什么判", "怎么判断", "原文", "译文", "上下文", "判定理由"
  ])) {
    return groundedReply(
      "相关结论同时参考原帖内容、维吾尔语原文与译文、评论上下文和已保存的审核结果。高风险判断主要由持续性人身攻击、低俗辱骂或性羞辱触发；涉及民族刻板印象和地域攻击的内容多判为中风险。",
      ["commentAttacks", "ethnicStereotype", "regionalAttack"]
    );
  }

  if (includesAny(normalized, ["正常内容", "无风险", "没有风险", "为什么没风险", "正常讨论"])) {
    return groundedReply(
      "641 条无风险内容主要涉及婚恋记录、家庭生活、日常交流、公益互助等主题。石榴红缘的 105 条内容目前均未发现风险线索；高频互动或涉及跨民族婚恋本身不构成风险，只有出现明确攻击、歧视、排斥或煽动表达时才进入风险研判。",
      ["normalWedding", "charityContent"]
    );
  }

  return groundedReply(
    "当前问题没有命中已准备的报告查询口径。你可以继续询问总体结论、重点对象对比、风险证据、人工复核内容或跨对象账号穿透。",
    [],
    "compact"
  );
}

function buildReportSummary(session: InvestigationSession): ReportSummary {
  if (isEthnicRelationsSession(session)) {
    return {
      id: "report-ethnic-relations-20260729",
      title: "维汉民族关系专项调查报告",
      totalCollected: 667,
      suspectedRisks: 26,
      suggestedReview: 26,
      keyAuthorCandidates: 4,
      findings: [
        "641 条内容未发现风险，正常婚恋、家庭生活与互助内容占样本主体；",
        "26 条风险内容主要由评论区触发，高中风险集中在人身攻击、低俗辱骂和性羞辱；",
        "发现少量民族刻板印象、地域攻击及排斥通婚表达，当前未见跨对象协同传播证据；",
        "识别 131 个跨对象互动账号，现有数据更支持共同受众特征，不宜直接认定为关联网络。"
      ],
      riskDistribution: [
        { name: "高风险", count: 4, percentage: 15.4 },
        { name: "中风险", count: 7, percentage: 26.9 },
        { name: "低风险", count: 15, percentage: 57.7 }
      ]
    };
  }

  return {
    id: `report-${Date.now()}`,
    title: `${session.draft.subject}研判报告`,
    totalCollected: 428,
    suspectedRisks: 42,
    suggestedReview: 11,
    keyAuthorCandidates: 8,
    findings: [
      `围绕‘${session.draft.subject}’话题开展全网巡查与特征聚类；`,
      "识别 42 条疑似违规线索，主要包含引流联系方式及盘口宣传；",
      "依据通用豁免规则自动排除 85% 正常学术、新闻与科普讨论；",
      "推荐对 8 个重点高频引流作者开展账号及关联图谱穿透。"
    ],
    riskDistribution: [
      { name: "外部联系方式引流", count: 21, percentage: 50 },
      { name: "盘口宣传与包赢诱导", count: 14, percentage: 33 },
      { name: "黑彩代理开户", count: 7, percentage: 17 }
    ]
  };
}

function restoreSessionFromAnalysisProgress(
  sessions: InvestigationSession[],
  investigationId: string | undefined,
  progress: InvestigationRouteState["restoreAnalysisProgress"]
) {
  if (!investigationId || !progress || progress.recordCount <= 0) return sessions;

  return sessions.map((session) => {
    if (
      session.id !== investigationId
      || session.executionPhase !== "idle"
      || session.status === "报告已生成"
    ) return session;

    const targetRecordCount = isEthnicRelationsSession(session) ? 10 : 4;
    const isCompleted = progress.recordCount >= targetRecordCount;
    const messages: InvestigationSession["messages"] = session.messages.map((message) => (
      message.type === "task_proposal" && message.proposalData
        ? {
            ...message,
            proposalData: {
              ...message.proposalData,
              platformsSelected: session.draft.platforms.length > 0 ? session.draft.platforms : ["dy"],
              platformsConfirmed: true
            }
          }
        : message
    ));

    if (!messages.some((message) => message.type === "agent_collaboration")) {
      messages.push({
        id: `msg-agent-restored-${Date.now()}`,
        sender: "assistant",
        timestamp: new Date().toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" }),
        type: "agent_collaboration"
      });
    }

    const restoredSession: InvestigationSession = {
      ...session,
      title: progress.investigationTitle || session.title,
      status: isCompleted ? "报告已生成" : "研判中",
      draft: {
        ...session.draft,
        platforms: session.draft.platforms.length > 0 ? session.draft.platforms : ["dy"],
        status: "已创建",
        confirmed: true
      },
      executionPhase: isCompleted ? "completed" : "audit_working",
      executionProgress: isCompleted
        ? 100
        : Math.min(95, Math.max(session.executionProgress, Math.round(progress.recordCount / targetRecordCount * 80))),
      messages
    };

    if (isCompleted && !messages.some((message) => message.type === "report_card")) {
      restoredSession.messages = [
        ...messages,
        {
          id: `msg-report-restored-${Date.now()}`,
          sender: "assistant",
          timestamp: new Date().toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" }),
          type: "report_card",
          reportData: buildReportSummary(restoredSession)
        }
      ];
    }

    return restoredSession;
  });
}

export function InvestigationPage({ initialSubView = null }: InvestigationPageProps) {
  const { user: applicationUser } = useApplicationAuth();
  const investigationId = useMatch("/investigation/:investigationId")?.params.investigationId;
  // Background recovery may finish after a user has selected another URL.
  const selectedInvestigationIdRef = useRef(investigationId);
  selectedInvestigationIdRef.current = investigationId;
  const location = useLocation();
  const navigate = useNavigate();
  // Legacy navigation payloads have no owner identity. Authenticated views reload
  // their state from the authorized API instead of restoring another login's payload.
  const routeState = (applicationUser ? {} : location.state || {}) as InvestigationRouteState;
  const [sessions, setSessions] = useState<InvestigationSession[]>(() => (
    restoreSessionFromAnalysisProgress(
      applicationUser ? [] : createInitialSessions(),
      investigationId,
      routeState.restoreAnalysisProgress
    )
  ));
  const [activeSessionId, setActiveSessionId] = useState<string>(() => (
    routeState.restoreInvestigationState?.activeSessionId
    && sessions.some((session) => session.id === routeState.restoreInvestigationState?.activeSessionId)
      ? routeState.restoreInvestigationState.activeSessionId
      : investigationId && sessions.some((session) => session.id === investigationId)
        ? investigationId
        : sessions[0]?.id || ""
  ));
  const [isSidebarCollapsed, setIsSidebarCollapsed] = useState(() => (
    window.matchMedia("(max-width: 760px)").matches
  ));
  const [activeDrawer, setActiveDrawer] = useState<DrawerType>(null);
  const [drawerSnapshot, setDrawerSnapshot] = useState<import("../../types/investigation").ChatMessage | null>(null);
  const workspacePathname = location.pathname.replace(/\/+$/, "").toLowerCase();
  const searchParams = new URLSearchParams(location.search);
  const requestedView = searchParams.get("view");
  const ruleSetId = searchParams.get("ruleSetId") || undefined;
  const activeSubView: SubViewType = workspacePathname.startsWith("/tasks") ? "tasks"
    : workspacePathname === "/risk" ? "risk"
    : workspacePathname === "/users" ? "users"
    : workspacePathname === "/crawler-accounts" ? "crawler-accounts"
    : requestedView === "audit-rules" || requestedView === "slang-library"
      || requestedView === "users" || requestedView === "crawler-accounts" || requestedView === "task-settings"
      ? requestedView : initialSubView;

  const setActiveSubView = (view: SubViewType) => {
    setActiveDrawer(null);
    const sessionId = sessions.find((session) => session.id === activeSessionId)?.id || sessions[0]?.id;
    const investigationPath = sessionId ? `/investigation/${encodeURIComponent(sessionId)}` : "/investigation";
    if (view === "tasks" || view === "risk") navigate(`/${view}`);
    else if (view === "users" || view === "crawler-accounts") navigate(`/${view}`);
    else navigate(view ? `${investigationPath}?view=${view}` : investigationPath);
  };
  const currentWorkspaceLocationRef = useRef(location);
  currentWorkspaceLocationRef.current = location;
  const [sendingMessageSessionId, setSendingMessageSessionId] = useState("");
  const [savingRelevanceSessionId, setSavingRelevanceSessionId] = useState("");
  const relevanceSaveRef = useRef(false);
  const [deletingSessionId, setDeletingSessionId] = useState("");
  const [deleteTarget, setDeleteTarget] = useState<{id: string; title: string} | null>(null);
  const [deletionNotice, setDeletionNotice] = useState("");
  const deletedSessionIdsRef = useRef(new Set<string>());
  const [confirmingCreationSessionId, setConfirmingCreationSessionId] = useState("");
  const [historicalWorkspacesLoaded, setHistoricalWorkspacesLoaded] = useState(false);
  const [workspacesLoaded, setWorkspacesLoaded] = useState(false);
  const [workspaceLoadError, setWorkspaceLoadError] = useState("");
  const [workspaceCreationError, setWorkspaceCreationError] = useState("");
  const creatingWorkspace = useRef(false);
  const composerDrafts = useRef(new Map<string, string>());
  const uploads = useUploadComposer(applicationUser?.id);
  const sendAdmissionRef = useRef<string | null>(null);
  const sendAttempts = useRef(new Map<string, { payload: string; clientMessageId: string }>());
  const composerMounted = useRef(true);
  const composerGeneration = useRef(0);
  useEffect(() => {
    composerMounted.current = true;
    composerGeneration.current++;
    setSendingMessageSessionId("");
    sendAttempts.current.clear();
    return () => { composerMounted.current = false; composerGeneration.current++; sendAdmissionRef.current = null; };
  }, [applicationUser?.id]);
  const subViewScrollRef = useRef<HTMLDivElement>(null);
  const loadingPublishedReportsRef = useRef(new Set<string>());
  const failedPublishedReportsRef = useRef(new Set<string>());
  const pendingTurnControllersRef = useRef(new Map<string, AbortController>());
  const runPollTimersRef = useRef(new Map<string, number>());
  const restoredWorkspaceIdsRef = useRef(new Set<string>());
  const generatingPreviewSessionsRef = useRef(new Set<string>());
  const loadingHistoricalWorkspacesRef = useRef(false);

  useEffect(() => {
    let active = true;
    void listInvestigationWorkspaces().then((items) => {
      if (!active) return;
      const restored = items.filter((item) => !deletedSessionIdsRef.current.has(item.workspace_session_id)).map((item): InvestigationSession => ({
        ...buildNewInvestigationWorkspaceSession(item.workspace_session_id, item.updated_at),
        title: item.title,
        updatedAt: formatSessionTimestamp(item.updated_at),
        updatedAtIso: item.updated_at,
        riskSummary: item.read_error ? undefined : item.risk_summary,
        status: item.read_error ? "读取异常"
          : item.run_status === "PUBLISHED" ? "报告已生成"
          : item.run_status === "AUDIT_COMPLETED" ? "审核完成"
          : item.run_status === "FAILED" ? "调查失败"
          : item.run_status === "INTERRUPTED" ? "调查已中断"
          : item.run_status ? "研判中"
          : item.presentation_stage === "confirmation" ? "等待确认" : "配置中"
      }));
      // Keep already loaded conversations and in-flight turns; summaries only fill missing rows.
      setSessions((current) => {
        const currentCreationSessions = current
          .filter((session) => Boolean(session.creationBinding))
          .map((session) => {
            const summary = restored.find((item) => item.id === session.id);
            return summary
              ? { ...session, riskSummary: summary.riskSummary }
              : session;
          });
        return sortInvestigationSessions([
          ...currentCreationSessions,
          ...restored.filter((session) => !current.some((existing) => existing.id === session.id)),
          ...current.filter((session) => !session.creationBinding)
        ]);
      });
    }).catch((error) => {
      console.error("Failed to load investigation workspaces", error);
      if (active) setWorkspaceLoadError("调查会话读取失败，请刷新后重试。");
    }).finally(() => { if (active) setWorkspacesLoaded(true); });
    return () => { active = false; };
  }, []);

  useEffect(() => {
    const prevTitle = document.title;
    document.title = "智能调查工作区 · 内容巡查研判平台";
    return () => {
      document.title = prevTitle;
    };
  }, []);

  useEffect(() => {
    const mobileViewport = window.matchMedia("(max-width: 760px)");
    const collapseForMobile = (event?: MediaQueryListEvent) => {
      if (event?.matches ?? mobileViewport.matches) {
        setIsSidebarCollapsed(true);
      }
    };
    collapseForMobile();
    mobileViewport.addEventListener("change", collapseForMobile);
    return () => mobileViewport.removeEventListener("change", collapseForMobile);
  }, []);

  useEffect(() => {
    if (loadingHistoricalWorkspacesRef.current) return;
    loadingHistoricalWorkspacesRef.current = true;
    void fetchHistoricalReportWorkspaces().then(async ({ items }) => {
      const historicalSessions = await Promise.all(items.map(async (workspace) => {
        const report = await fetchPublishedReportVersion(workspace.report_version_id);
        return buildHistoricalReportSession(workspace, report);
      }));
      setSessions((current) => sortInvestigationSessions([
        ...historicalSessions.filter((session) => !deletedSessionIdsRef.current.has(session.id)),
        ...current.filter((session) => (
          Boolean(session.creationBinding)
          && !historicalSessions.some((historical) => historical.id === session.id)
        ))
      ]));
      const requestedHistorical = investigationId
        ? historicalSessions.find((session) => session.id === investigationId)
        : null;
      if (selectedInvestigationIdRef.current !== investigationId) return;
      const currentLocation = currentWorkspaceLocationRef.current;
      const isInvestigationView = currentLocation.pathname.startsWith("/investigation")
        && !new URLSearchParams(currentLocation.search).has("view");
      if (!isInvestigationView || currentLocation.pathname !== location.pathname) return;
      if (requestedHistorical) {
        setActiveSessionId(requestedHistorical.id);
      } else if (!investigationId && historicalSessions[0] && !new URLSearchParams(window.location.search).has("view")) {
        setActiveSessionId(historicalSessions[0].id);
        navigate(`/investigation/${encodeURIComponent(historicalSessions[0].id)}`, {
          replace: true
        });
      }
    }).catch((error) => {
      console.error("Failed to load historical report workspaces", error);
      setWorkspaceLoadError("历史报告读取失败，请刷新后重试。");
    }).finally(() => {
      setHistoricalWorkspacesLoaded(true);
    });
  }, [investigationId, navigate]);

  useEffect(() => {
    if (
      !investigationId?.startsWith("investigation-session:")
      || restoredWorkspaceIdsRef.current.has(investigationId)
    ) return;
    restoredWorkspaceIdsRef.current.add(investigationId);
    void getInvestigationWorkspaceState(investigationId).then((state) => {
      if (deletedSessionIdsRef.current.has(investigationId)) return;
      const target = state.workspace.monitored_target;
      if (target && !state.messages.length && !composerDrafts.current.has(investigationId)) {
        composerDrafts.current.set(investigationId, initialTargetPrompt(target));
      }
      const restored = restoreInvestigationWorkspace(state);
      setSessions((current) => {
        const previous = current.find((session) => (
          session.id === restored.id
          || session.creationBinding?.workspaceSessionId === restored.id
        ));
        const restoredWithSummary = {
          ...restored,
          riskSummary: previous?.riskSummary
        };
        return sortInvestigationSessions([
          restoredWithSummary,
          ...current.filter((session) => (
            session.id !== restored.id
            && session.creationBinding?.workspaceSessionId !== restored.id
          ))
        ]);
      });
      if (selectedInvestigationIdRef.current === investigationId) {
        setActiveSessionId(restored.id);
        setActiveDrawer(null);
      }
    }).catch((error) => {
      if (deletedSessionIdsRef.current.has(investigationId)) return;
      if (error instanceof ApiError && error.status === 404) {
        if (selectedInvestigationIdRef.current === investigationId) {
          setDeletionNotice("会话不存在或已删除。");
          navigate("/investigation", { replace: true });
        }
        return;
      }
      const message = error instanceof Error ? error.message : "无法读取调查工作区";
      setSessions((current) => {
        const previous = current.find((session) => session.id === investigationId);
        const failed = buildWorkspaceRecoveryErrorSession(
          investigationId,
          message,
          previous?.updatedAtIso
        );
        return sortInvestigationSessions([
          failed,
          ...current.filter((session) => (
            session.id !== investigationId
            && session.creationBinding?.workspaceSessionId !== investigationId
          ))
        ]);
      });
      if (selectedInvestigationIdRef.current === investigationId) setActiveSessionId(investigationId);
    });
  }, [investigationId]);

  useEffect(() => {
    if (!activeSubView || !subViewScrollRef.current) return;
    subViewScrollRef.current.scrollTop = routeState.restoreScrollTop ?? 0;
  }, [activeSubView, location.pathname, routeState.restoreScrollTop]);

  useEffect(() => {
    if (
      !investigationId
      || activeSessionId === investigationId
      || !sessions.some((session) => session.id === investigationId)
    ) return;
    setActiveSessionId(investigationId);
    setActiveDrawer(null);
  }, [activeSessionId, investigationId, sessions]);

  useEffect(() => {
    if (!investigationId) return;
    const cachedCreationSession = sessions.find(
      (session) => session.id === investigationId && session.creationBinding
    );
    const cachedWorkspaceSessionId = cachedCreationSession?.creationBinding?.workspaceSessionId;
    if (
      cachedWorkspaceSessionId
      && cachedWorkspaceSessionId !== investigationId
    ) {
      navigate(
        `/investigation/${encodeURIComponent(cachedWorkspaceSessionId)}${location.search}`,
        { replace: true }
      );
      return;
    }
    if (sessions.some((session) => session.id === investigationId)) return;
    if (investigationId.startsWith("investigation-session:")) return;
    if (
      investigationId.startsWith("historical-report-")
      && !historicalWorkspacesLoaded
    ) return;
    const nextId = sessions.find((session) => session.id === activeSessionId)?.id || sessions[0]?.id;
    navigate(`${nextId ? `/investigation/${encodeURIComponent(nextId)}` : "/investigation"}${location.search}`, { replace: true });
  }, [activeSessionId, historicalWorkspacesLoaded, investigationId, location.search, navigate, sessions]);

  useEffect(() => {
    if (!applicationUser || workspacePathname !== "/investigation" || investigationId || initialSubView || !sessions.length) return;
    const nextId = sessions.find((session) => session.id === activeSessionId)?.id || sessions[0].id;
    setActiveSessionId(nextId);
    navigate(`/investigation/${encodeURIComponent(nextId)}${location.search}`, { replace: true });
  }, [activeSessionId, applicationUser, investigationId, initialSubView, sessions, workspacePathname, location.search, navigate]);

  const activeSession = sessions.find((s) => s.id === activeSessionId) || sessions[0]
    || buildNewInvestigationWorkspaceSession("empty-workspace");
  const activeRuleSet = applicationUser || activeSession.creationBinding
    ? undefined
    : mockAuditRuleSets.find((ruleSet) => ruleSet.name === activeSession.draft.matchedRuleSet)
      || mockAuditRuleSets[0];

  // Helper to update state of active session
  const updateActiveSession = (updater: (prev: InvestigationSession) => InvestigationSession) => {
    setSessions((prevSessions) =>
      prevSessions.map((s) => (s.id === activeSessionId ? updater(s) : s))
    );
  };

  const continuePublishedReportTurn = useCallback(async (
    uiSessionId: string,
    workspaceSessionId: string,
    runId: string,
    historicalWorkspaceId: string,
    turnId: string,
    clientMessageId: string,
    initialAfterSequence = 0,
    resumeAttempted = false
  ) => {
    if (pendingTurnControllersRef.current.has(turnId)) return;
    const controller = new AbortController();
    pendingTurnControllersRef.current.set(turnId, controller);
    setSendingMessageSessionId(uiSessionId);

    const waitOptions = (afterSequence = 0, resumeReplay = false) => ({
      signal: controller.signal,
      afterSequence,
      resumeReplay,
      onEvent: (event: import("../../types/investigations").InvestigationTurnEvent) => {
        setSessions((current) => current.map((item) => (
          item.id === uiSessionId
          && item.reportBinding?.pendingTurn?.turnId === turnId
            ? {
                ...item,
                reportBinding: {
                  ...item.reportBinding,
                  pendingTurn: {
                    ...item.reportBinding.pendingTurn,
                    stage: event.stage,
                    afterSequence: event.sequence,
                    recovering: false
                  }
                }
              }
            : item
        )));
        if (historicalWorkspaceId && clientMessageId) {
          storeHistoricalPendingTurn(historicalWorkspaceId, {
            client_message_id: clientMessageId,
            turn_id: turnId,
            after_sequence: event.sequence
          });
        }
      },
      onActivity: (event: import("../../types/investigations").InvestigationActivityEvent) => {
        setSessions((current) => current.map((item) => (
          item.id === uiSessionId
          && item.reportBinding?.pendingTurn?.turnId === turnId
            ? {
                ...item,
                reportBinding: {
                  ...item.reportBinding,
                  pendingTurn: {
                    ...item.reportBinding.pendingTurn,
                    afterSequence: event.sequence,
                    recovering: false,
                    activityEvents: mergeInvestigationActivityEvent(
                      item.reportBinding.pendingTurn.activityEvents,
                      event
                    )
                  }
                }
              }
            : item
        )));
        if (historicalWorkspaceId && clientMessageId) {
          storeHistoricalPendingTurn(historicalWorkspaceId, {
            client_message_id: clientMessageId,
            turn_id: turnId,
            after_sequence: event.sequence
          });
        }
      },
      onAnswerDelta: (event: import("../../types/investigations").InvestigationAnswerDeltaEvent) => {
        setSessions((current) => current.map((item) => (
          item.id === uiSessionId
          && item.reportBinding?.pendingTurn?.turnId === turnId
            ? {
                ...item,
                reportBinding: {
                  ...item.reportBinding,
                  pendingTurn: {
                    ...item.reportBinding.pendingTurn,
                    afterSequence: event.sequence,
                    recovering: false,
                    answerDraft: mergeInvestigationAnswerDelta(
                      item.reportBinding.pendingTurn.answerDraft,
                      event
                    )
                  }
                }
              }
            : item
        )));
        if (historicalWorkspaceId && clientMessageId) {
          storeHistoricalPendingTurn(historicalWorkspaceId, {
            client_message_id: clientMessageId,
            turn_id: turnId,
            after_sequence: event.sequence
          });
        }
      },
      onAnswerReset: (event: import("../../types/investigations").InvestigationAnswerResetEvent) => {
        setSessions((current) => current.map((item) => (
          item.id === uiSessionId
          && item.reportBinding?.pendingTurn?.turnId === turnId
            ? {
                ...item,
                reportBinding: {
                  ...item.reportBinding,
                  pendingTurn: {
                    ...item.reportBinding.pendingTurn,
                    afterSequence: event.sequence,
                    recovering: false,
                    answerDraft: applyInvestigationAnswerReset(
                      item.reportBinding.pendingTurn.answerDraft,
                      event
                    )
                  }
                }
              }
            : item
        )));
        if (historicalWorkspaceId && clientMessageId) {
          storeHistoricalPendingTurn(historicalWorkspaceId, {
            client_message_id: clientMessageId,
            turn_id: turnId,
            after_sequence: event.sequence
          });
        }
      }
    });
    const waitForTerminal = (afterSequence = 0, resumeReplay = false) => (
      workspaceSessionId && runId
        ? waitForInvestigationWorkspaceReportTurn(
            workspaceSessionId,
            runId,
            turnId,
            waitOptions(afterSequence, resumeReplay)
          )
        : historicalWorkspaceId
          ? waitForHistoricalReportTurn(
              historicalWorkspaceId,
              turnId,
              waitOptions(afterSequence, resumeReplay)
            )
          : Promise.reject(new Error("Published report workspace is unavailable"))
    );

    try {
      let result = await waitForTerminal(initialAfterSequence);
      if (result.status === "interrupted" && result.retryable && !resumeAttempted) {
        resumeAttempted = true;
        setSessions((current) => current.map((item) => (
          item.id === uiSessionId
          && item.reportBinding?.pendingTurn?.turnId === turnId
            ? {
                ...item,
                reportBinding: {
                  ...item.reportBinding,
                  pendingTurn: {
                    ...item.reportBinding.pendingTurn,
                    stage: "accepted",
                    resumeAttempted: true,
                    recovering: true
                  }
                }
              }
            : item
        )));
        if (workspaceSessionId && runId) {
          await resumeInvestigationWorkspaceReportTurn(
            workspaceSessionId,
            runId,
            turnId
          );
        } else if (historicalWorkspaceId) {
          await resumeHistoricalReportTurn(historicalWorkspaceId, turnId);
        } else {
          throw new Error("Published report workspace is unavailable");
        }
        result = await waitForTerminal(
          result.event_sequence || 0,
          !result.event_sequence
        );
      }

      const answer = result.status === "completed"
        ? result.answer.trim()
        : result.safe_message.trim();
      if (!answer) throw new Error("Investigation Turn returned no public answer");
      if (historicalWorkspaceId) clearHistoricalPendingTurn(historicalWorkspaceId);
      setSessions((current) => current.map((item) => {
        if (item.id !== uiSessionId || !item.reportBinding) return item;
        const answerId = `msg-answer-${turnId}`;
        const activityMessage = activityTimelineMessage(
          turnId,
          item.reportBinding.pendingTurn?.activityEvents
        );
        let messages = item.messages;
        if (activityMessage && !messages.some((message) => message.id === activityMessage.id)) {
          messages = [...messages, activityMessage];
        }
        if (!messages.some((message) => message.id === answerId)) {
          messages = [
            ...messages,
            {
              id: answerId,
              sender: "assistant",
              timestamp: new Date().toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" }),
              content: answer,
              type: result.status === "completed" ? "grounded_answer" : "text"
            }
          ];
        }
        return {
          ...item,
          updatedAt: "刚刚",
          updatedAtIso: result.updated_at,
          reportBinding: {
            ...item.reportBinding,
            pendingTurn: undefined
          },
          messages
        };
      }));
    } catch (error) {
      if (!controller.signal.aborted) {
        console.error("Failed to finish published report question", error);
        if (historicalWorkspaceId) clearHistoricalPendingTurn(historicalWorkspaceId);
        setSessions((current) => current.map((item) => {
          if (item.id !== uiSessionId || !item.reportBinding) return item;
          const answerId = `msg-answer-error-${turnId}`;
          const activityMessage = activityTimelineMessage(
            turnId,
            item.reportBinding.pendingTurn?.activityEvents
          );
          let messages = item.messages;
          if (activityMessage && !messages.some((message) => message.id === activityMessage.id)) {
            messages = [...messages, activityMessage];
          }
          if (!messages.some((message) => message.id === answerId)) {
            messages = [
              ...messages,
              {
                id: answerId,
                sender: "assistant",
                timestamp: new Date().toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" }),
                content: "这次报告问答暂时无法完成，请稍后重试。",
                type: "text"
              }
            ];
          }
          return {
            ...item,
            reportBinding: {
              ...item.reportBinding,
              pendingTurn: undefined
            },
            messages
          };
        }));
      }
    } finally {
      pendingTurnControllersRef.current.delete(turnId);
      setSendingMessageSessionId((current) => current === uiSessionId ? "" : current);
    }
  }, []);

  const sendPublishedReportQuestion = async (
    session: InvestigationSession,
    text: string,
    clientMessageId: string
  ) => {
    const binding = session.reportBinding;
    if (!binding) return;

    try {
      if (session.creationBinding?.run) {
        const result = await sendInvestigationWorkspaceReportTurn(
          session.creationBinding.workspaceSessionId,
          session.creationBinding.run.run_id,
          { clientMessageId, content: text }
        );
        setSessions((current) => current.map((item) => (
          item.id === session.id && item.reportBinding
            ? {
                ...item,
                updatedAt: "刚刚",
                updatedAtIso: result.updated_at,
                reportBinding: {
                  ...item.reportBinding,
                  pendingTurn: {
                    turnId: result.turn_id,
                    clientMessageId,
                    stage: "accepted",
                    afterSequence: 0,
                    recovering: false,
                    activityEvents: []
                  }
                }
              }
            : item
        )));
        return;
      }

      if (!binding.workspaceId) {
        throw new Error("Historical report workspace is unavailable");
      }
      const result = await sendHistoricalReportTurn(binding.workspaceId, {
        clientMessageId,
        content: text
      });
      storeHistoricalPendingTurn(binding.workspaceId, {
        client_message_id: clientMessageId,
        turn_id: result.turn_id,
        after_sequence: 0
      });
      setSessions((current) => current.map((item) => (
        item.id === session.id && item.reportBinding
          ? {
              ...item,
              updatedAt: "刚刚",
              updatedAtIso: result.updated_at,
              reportBinding: {
                ...item.reportBinding,
                pendingTurn: {
                  turnId: result.turn_id,
                  clientMessageId,
                  stage: "accepted",
                  afterSequence: 0,
                  recovering: false,
                  activityEvents: []
                }
              }
            }
          : item
      )));
    } catch (error) {
      console.error("Failed to answer published report question", error);
      setSessions((current) => current.map((item) => (
        item.id === session.id
          ? {
              ...item,
              messages: [
                ...item.messages,
                {
                  id: `msg-answer-error-${Date.now()}`,
                  sender: "assistant",
                  timestamp: new Date().toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" }),
                  content: "这次报告问答暂时无法完成，请稍后重试。",
                  type: "text"
                }
              ]
            }
          : item
      )));
      setSendingMessageSessionId((current) => current === session.id ? "" : current);
    }
  };

  useEffect(() => {
    sessions.forEach((session) => {
      const pending = session.reportBinding?.pendingTurn;
      const creation = session.creationBinding;
      const run = creation?.run;
      if (!pending || pendingTurnControllersRef.current.has(pending.turnId)) return;
      void continuePublishedReportTurn(
        session.id,
        creation?.workspaceSessionId || "",
        run?.run_id || "",
        session.reportBinding?.workspaceId || "",
        pending.turnId,
        pending.clientMessageId,
        pending.afterSequence || 0
      );
    });
  }, [continuePublishedReportTurn, sessions]);

  useEffect(() => () => {
    pendingTurnControllersRef.current.forEach((controller) => controller.abort());
    pendingTurnControllersRef.current.clear();
    runPollTimersRef.current.forEach((timer) => window.clearTimeout(timer));
    runPollTimersRef.current.clear();
  }, []);

  // Session switching
  const handleSelectSession = (id: string) => {
    setActiveSessionId(id);
    setActiveDrawer(null);
    if (window.matchMedia("(max-width: 760px)").matches) {
      setIsSidebarCollapsed(true);
    }
    navigate(`/investigation/${encodeURIComponent(id)}`);
  };

  const openNewWorkspace = async (target?: ProfileInvestigationTarget) => {
    if (creatingWorkspace.current) return;
    creatingWorkspace.current = true;
    setWorkspaceCreationError("");
    try {
      const { workspace, prompt } = await createProfileInvestigation(target);
      const newId = workspace.workspace_session_id;
      const newSession = buildNewInvestigationWorkspaceSession(newId, workspace.updated_at);
      if (prompt && !sessions.some((item) => item.id === newId)) {
        restoredWorkspaceIdsRef.current.add(newId);
        composerDrafts.current.set(newId, prompt);
      }
      setSessions((prev) => prev.some((item) => item.id === newId) ? prev : sortInvestigationSessions([newSession, ...prev]));
      setActiveSessionId(newId);
      setActiveDrawer(null);
      if (window.matchMedia("(max-width: 760px)").matches) {
        setIsSidebarCollapsed(true);
      }
      navigate(`/investigation/${encodeURIComponent(newId)}`);
    } finally {
      creatingWorkspace.current = false;
    }
  };

  const handleNewInvestigation = async () => {
    try {
      await openNewWorkspace();
    } catch (error) {
      const message = error instanceof Error ? error.message : "无法创建调查工作区";
      setWorkspaceCreationError(`新调查创建失败：${message}`);
    }
  };

  // Rename session
  const handleRenameSession = (id: string, newTitle: string) => {
    setSessions((prev) =>
      prev.map((s) => (s.id === id ? { ...s, title: newTitle } : s))
    );
  };

  // Delete session
  const handleDeleteSession = async (id: string) => {
    if (deletingSessionId) return;
    const session = sessions.find((item) => item.id === id);
    if (!session) return;
    const workspaceId = session.creationBinding?.workspaceSessionId || session.reportBinding?.workspaceId;
    if (!workspaceId) {
      setDeletionNotice("会话尚未加载完成，请稍后再试。");
      return;
    }
    setDeletingSessionId(id);
    setDeletionNotice("");
    try {
      await deleteInvestigationWorkspace(workspaceId, !session.creationBinding);
    } catch (error) {
      setDeletionNotice(`删除失败：${error instanceof Error ? error.message : "请稍后重试。"}`);
      setDeletingSessionId("");
      return;
    }
    composerDrafts.current.delete(id);
    uploads.clear(workspaceId);
    sendAttempts.current.delete(id);
    setSendingMessageSessionId(current => current === id ? "" : current);
    if (sendAdmissionRef.current?.startsWith(`${id}/`)) sendAdmissionRef.current = null;
    deletedSessionIdsRef.current.add(id);
    const pending = session.reportBinding?.pendingTurn?.turnId || session.creationBinding?.pendingTurnId;
    if (pending) pendingTurnControllersRef.current.get(pending)?.abort();
    runPollTimersRef.current.forEach((timer, key) => {
      if (key.startsWith(`${id}/`)) {
        window.clearTimeout(timer);
        runPollTimersRef.current.delete(key);
      }
    });
    if (session.reportBinding?.workspaceId) clearHistoricalPendingTurn(session.reportBinding.workspaceId);
    const filtered = sessions.filter((session) => session.id !== id);
    setSessions((current) => current.filter((item) => item.id !== id));
    setDeletingSessionId("");
    setDeleteTarget(null);
    setDeletionNotice("会话及关联报告已永久删除。");

    if (activeSessionId === id) {
      setActiveDrawer(null);
      const nextSession = filtered[0];
      if (nextSession) {
        setActiveSessionId(nextSession.id);
        if (!activeSubView) navigate(`/investigation/${encodeURIComponent(nextSession.id)}`);
      } else {
        setActiveSessionId("");
        if (!activeSubView) navigate("/investigation");
      }
    }
  };

  // Update draft keywords
  const handleUpdateDraftKeywords = (keywords: string[]) => {
    updateActiveSession((session) => ({
      ...session,
      draft: {
        ...session.draft,
        keywords
      }
    }));
  };

  const handleSaveRelevanceScope = async (targetText: string, operationId: string, clarificationTargetText?: string) => {
    const session = activeSession;
    const binding = session.creationBinding;
    const draft = binding?.draft;
    if (!binding || !draft || draft.status !== "DRAFT" || session.draft.confirmed || binding.run
      || sendingMessageSessionId || binding.pendingTurnId || confirmingCreationSessionId || relevanceSaveRef.current) {
      throw new Error("当前草案正在处理或不可修改，请稍后重试。");
    }
    relevanceSaveRef.current = true;
    setSavingRelevanceSessionId(session.id);
    const refresh = async () => {
      const state = await getInvestigationWorkspaceState(binding.workspaceSessionId);
      const restored = restoreInvestigationWorkspace(state);
      if (deletedSessionIdsRef.current.has(session.id)) return;
      setSessions(current => current.map(item => item.id === session.id ? restored : item));
    };
    try {
      await updateInvestigationRelevanceScope(binding.workspaceSessionId, draft.id, {
        expectedRevision: draft.current_revision, operationId, targetText, clarificationTargetText
      });
      await refresh();
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) await refresh();
      throw error;
    } finally {
      relevanceSaveRef.current = false;
      setSavingRelevanceSessionId("");
    }
  };

  const persistCreationLexicon = async (
    content: DraftLexiconContent
  ): Promise<PublicInvestigationDraft> => {
    const session = activeSession;
    const binding = session.creationBinding;
    const draft = binding?.draft;
    if (!binding || !draft || draft.configuration.investigation.mode !== "search") {
      throw new Error("当前没有可编辑的调查 Draft。");
    }
    const keywords = projectLexiconSearchTerms(content);
    if (!keywords.length) throw new Error("至少需要一个启用的搜索词。");
    const currentPlan = draft.configuration.investigation.recall_plan;
    if (
      currentPlan.strategy === "temporary_terms"
      && currentPlan.lexicon_content
      && JSON.stringify(currentPlan.lexicon_content) === JSON.stringify(content)
      && JSON.stringify(currentPlan.terms) === JSON.stringify(keywords)
    ) {
      return draft;
    }
    const configuration = {
      ...draft.configuration,
      investigation: {
        mode: "search" as const,
        recall_plan: {
          strategy: "temporary_terms" as const,
          terms: keywords,
          source_lexicon_ids:
            currentPlan.strategy === "temporary_terms"
              ? currentPlan.source_lexicon_ids
              : [currentPlan.lexicon_id],
          lexicon_content: content
        }
      }
    };
    try {
      const updated = await updateInvestigationDraft(draft.id, {
        expectedRevision: draft.current_revision,
        title: draft.title,
        objective: draft.objective,
        configuration
      });
      const preview = await getConfirmationPreview(draft.id);
      setSessions((current) => current.map((item) => (
        item.id === session.id && item.creationBinding
          ? {
              ...item,
              draft: { ...item.draft, keywords: preview.resolved_search_terms },
              creationBinding: {
                ...item.creationBinding,
                draft: updated,
                confirmationPreview: preview,
                suggestion: item.creationBinding.suggestion
                  ? {
                      ...item.creationBinding.suggestion,
                      search_terms: preview.resolved_search_terms,
                      ruleset_revision: preview.ruleset_revision
                    }
                  : undefined,
                confirmationKey: buildConfirmationIdempotencyKey(
                  item.creationBinding.workspaceSessionId,
                  updated.id,
                  updated.current_revision
                ),
                error: undefined
              }
            }
          : item
      )));
      return updated;
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) {
        const [currentDraft, preview] = await Promise.all([
          getInvestigationDraft(draft.id),
          getConfirmationPreview(draft.id)
        ]);
        setSessions((current) => current.map((item) => (
          item.id === session.id && item.creationBinding
            ? {
                ...item,
                draft: { ...item.draft, keywords: preview.resolved_search_terms },
                creationBinding: {
                  ...item.creationBinding,
                  draft: currentDraft,
                  confirmationPreview: preview,
                  suggestion: item.creationBinding.suggestion
                    ? {
                        ...item.creationBinding.suggestion,
                        selected_platform: preview.platform === "wb"
                          ? item.creationBinding.suggestion.selected_platform
                          : preview.platform,
                        search_terms: preview.resolved_search_terms,
                        ruleset_revision: preview.ruleset_revision
                      }
                    : undefined,
                  confirmationKey: buildConfirmationIdempotencyKey(
                    item.creationBinding.workspaceSessionId,
                    currentDraft.id,
                    currentDraft.current_revision
                  ),
                  error: "配置已被更新，已重新载入最新 Draft/Preview，请确认后再次保存。"
                }
              }
            : item
        )));
        throw new Error("配置已被更新，已重新载入最新 Draft；请核对后再次应用。");
      }
      const message = error instanceof Error ? error.message : "搜索词保存失败";
      setSessions((current) => current.map((item) => (
        item.id === session.id && item.creationBinding
          ? {
              ...item,
              creationBinding: { ...item.creationBinding, error: message }
            }
          : item
      )));
      throw error instanceof Error ? error : new Error(message);
    }
  };

  const handleApplyCreationLexicon = async (content: DraftLexiconContent) => {
    await persistCreationLexicon(content);
    return true;
  };

  const handleSaveCreationLexicon = async (content: DraftLexiconContent) => {
    const currentDraft = activeSession.creationBinding?.draft;
    if (!currentDraft) throw new Error("当前没有可保存的调查 Draft。");
    const latestDraft = activeSession.draft.confirmed
      ? currentDraft
      : await persistCreationLexicon(content);
    const result = await saveInvestigationDraftLexicon(latestDraft.id, {
      expectedRevision: latestDraft.current_revision,
      operationId: `draft-lexicon:${latestDraft.id}:r${latestDraft.current_revision}`
    });
    return { resourceId: result.resource_id };
  };

  // Pilot creation Drafts use one real platform revision at a time.
  const handleUpdateDraftPlatforms = (platforms: PlatformCode[]) => {
    const session = activeSession;
    const binding = session.creationBinding;
    const creationDraft = binding?.draft;
    const selected = platforms[0];
    if (binding && creationDraft) {
      const candidate = binding.suggestion?.platform_options.find(
        (platform) => platform.id === selected && platform.available
      );
      if (!candidate || creationDraft.configuration.platform === candidate.id) return;
      const configuration = {
        ...creationDraft.configuration,
        platform: candidate.id
      };
      void updateInvestigationDraft(creationDraft.id, {
        expectedRevision: creationDraft.current_revision,
        title: creationDraft.title,
        objective: creationDraft.objective,
        configuration
      }).then(async (updated) => {
        const preview = await getConfirmationPreview(updated.id);
        setSessions((current) => current.map((item) => (
          item.id === session.id && item.creationBinding
            ? {
                ...item,
                draft: {
                  ...item.draft,
                  platforms: candidate.id === "local" ? [] : [candidate.id],
                  keywords: preview.resolved_search_terms,
                  matchedRuleSet: preview.temporary_ruleset ? `本次使用临时规则：${preview.temporary_ruleset.content.name}` : preview.ruleset_revision?.name || "尚未绑定审核规则",
                  analysisPlanName: preview.temporary_ruleset ? `本次使用临时规则：${preview.temporary_ruleset.content.name}` : preview.ruleset_revision?.name || "尚未选择审核规则"
                },
                creationBinding: {
                  ...item.creationBinding,
                  draft: updated,
                  confirmationPreview: preview,
                  suggestion: item.creationBinding.suggestion
                    ? {
                        ...item.creationBinding.suggestion,
                        selected_platform: candidate.id,
                        search_terms: preview.resolved_search_terms,
                        ruleset_revision: preview.ruleset_revision
                      }
                    : undefined,
                  confirmationKey: buildConfirmationIdempotencyKey(
                    item.creationBinding.workspaceSessionId,
                    updated.id,
                    updated.current_revision
                  ),
                  error: undefined
                }
              }
            : item
        )));
      }).catch(async (error) => {
        if (error instanceof ApiError && error.status === 409) {
          const state = await getInvestigationWorkspaceState(binding.workspaceSessionId);
          const restored = restoreInvestigationWorkspace(state);
          setSessions((current) => current.map((item) => (
            item.id === session.id
              ? {
                  ...restored,
                  creationBinding: restored.creationBinding
                    ? {
                        ...restored.creationBinding,
                        error: "平台配置已被更新，已重新载入最新 Draft/Preview。"
                      }
                    : restored.creationBinding
                }
              : item
          )));
          return;
        }
        const message = error instanceof Error ? error.message : "平台保存失败";
        setSessions((current) => current.map((item) => (
          item.id === session.id && item.creationBinding
            ? {
                ...item,
                creationBinding: { ...item.creationBinding, error: message }
              }
            : item
        )));
      });
      return;
    }
    updateActiveSession((current) => ({
      ...current,
      draft: {
        ...current.draft,
        platforms: selected ? [selected] : []
      }
    }));
  };

  const handleGenerateTaskConfig = (proposalMessageId: string) => {
    const creationSession = activeSession;
    const binding = creationSession.creationBinding;
    const creationDraft = binding?.draft;
    if (binding && creationDraft) {
      if (
        binding.presentationStage === "confirmation"
        || generatingPreviewSessionsRef.current.has(creationSession.id)
      ) return;
      generatingPreviewSessionsRef.current.add(creationSession.id);
      const clientMessageId = createClientMessageId(creationSession.id);
      void generateInvestigationConfirmationPreview(
        binding.workspaceSessionId,
        {
          clientMessageId,
          draftId: creationDraft.id,
          expectedRevision: creationDraft.current_revision
        }
      ).then(async () => {
        const state = await getInvestigationWorkspaceState(binding.workspaceSessionId);
        const restored = restoreInvestigationWorkspace(state);
        setSessions((current) => current.map((item) => (
          item.id === creationSession.id ? restored : item
        )));
      }).catch(async (error) => {
        if (error instanceof ApiError && error.status === 409) {
          try {
            const state = await getInvestigationWorkspaceState(binding.workspaceSessionId);
            const restored = restoreInvestigationWorkspace(state);
            setSessions((current) => current.map((item) => (
              item.id === creationSession.id
                ? {
                    ...restored,
                    creationBinding: restored.creationBinding
                      ? {
                          ...restored.creationBinding,
                          error: "Draft revision 已变化，已重新载入当前建议，请再次生成任务配置。"
                        }
                      : restored.creationBinding
                  }
                : item
            )));
            return;
          } catch {
            // Fall through to the original structured error below.
          }
        }
        const message = error instanceof Error ? error.message : "任务配置生成失败";
        setSessions((current) => current.map((item) => (
          item.id === creationSession.id && item.creationBinding
            ? {
                ...item,
                creationBinding: { ...item.creationBinding, error: message }
              }
            : item
        )));
      }).finally(() => {
        generatingPreviewSessionsRef.current.delete(creationSession.id);
      });
      return;
    }
    updateActiveSession((session) => {
      if (session.draft.platforms.length === 0) return session;

      const timestamp = Date.now();
      const nowTime = new Date().toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" });
      const platformNames = session.draft.platforms.map(
        (code) => platformOptionsList.find((platform) => platform.code === code)?.label || code
      );
      const platformSentence = platformNames.length <= 2
        ? platformNames.join("和")
        : `${platformNames.slice(0, -1).join("、")}和${platformNames[platformNames.length - 1]}`;

      return {
        ...session,
        status: "等待确认",
        draft: {
          ...session.draft,
          status: "等待确认",
          confirmed: false
        },
        messages: [
          ...session.messages.map((message) => (
            message.id === proposalMessageId && message.proposalData
              ? {
                  ...message,
                  proposalData: {
                    ...message.proposalData,
                    platformsSelected: session.draft.platforms,
                    platformsConfirmed: true
                  }
                }
              : message
          )),
          {
            id: `msg-u-platforms-${timestamp}`,
            sender: "user",
            timestamp: nowTime,
            content: `采集${platformSentence}。`
          },
          {
            id: `msg-a-confirm-${timestamp}`,
            sender: "assistant",
            timestamp: nowTime,
            content: "已根据你的调查目标和平台选择生成任务配置，请确认。"
          },
          {
            id: `msg-task-confirm-${timestamp}`,
            sender: "assistant",
            timestamp: nowTime,
            type: "task_confirmation"
          }
        ]
      };
    });
  };

  const pollCreationRun = (
    uiSessionId: string,
    workspaceSessionId: string,
    runId: string
  ) => {
    const pollKey = `${uiSessionId}/${runId}`;
    if (runPollTimersRef.current.has(pollKey)) return;
    runPollTimersRef.current.set(pollKey, 0);
    const poll = async () => {
      try {
        const run = await getInvestigationRun(runId);
        if (!runPollTimersRef.current.has(pollKey) || deletedSessionIdsRef.current.has(uiSessionId)) {
          runPollTimersRef.current.delete(pollKey);
          return;
        }
        setSessions((current) => current.map((item) => item.id === uiSessionId ? applyWorkspaceRun(item, run) : item));
        if (run.status === "PUBLISHED" && run.report_version_id) {
          runPollTimersRef.current.delete(pollKey);
          void attachPublishedReport(
            uiSessionId,
            "",
            run.report_version_id,
            workspaceSessionId,
            runId
          );
          return;
        }
        if (run.status === "AUDIT_COMPLETED" && !shouldPollInvestigationRun(run)) {
          runPollTimersRef.current.delete(pollKey);
          return;
        }
        if (!shouldPollInvestigationRun(run)) {
          runPollTimersRef.current.delete(pollKey);
          return;
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : "调查状态读取失败";
        setSessions((current) => current.map((item) => (
          item.id === uiSessionId && item.creationBinding
            ? {
                ...item,
                creationBinding: { ...item.creationBinding, error: message }
              }
            : item
        )));
      }
      if (!runPollTimersRef.current.has(pollKey) || deletedSessionIdsRef.current.has(uiSessionId)) return;
      const timer = window.setTimeout(poll, 700);
      runPollTimersRef.current.set(pollKey, timer);
    };
    void poll();
  };

  const confirmCreationInvestigation = async () => {
    const session = activeSession;
    const binding = session.creationBinding;
    const boundDraft = binding?.draft;
    if (!binding || !boundDraft) return;
    const refreshChangedConfirmation = async () => {
      const state = await getInvestigationWorkspaceState(binding.workspaceSessionId);
      if (deletedSessionIdsRef.current.has(session.id)) return;
      const restored = restoreInvestigationWorkspace(state);
      setSessions(current => current.map(item => item.id === session.id ? {
        ...restored,
        creationBinding: restored.creationBinding ? {
          ...restored.creationBinding,
          error: "配置版本已变化，已刷新附件清单和配置，请核对后重新确认。"
        } : restored.creationBinding
      } : item));
    };
    setConfirmingCreationSessionId(session.id);
    try {
      // Confirmation authorizes only the revision visible when the user clicked.
      const [draft, preview] = await Promise.all([
        getInvestigationDraft(boundDraft.id),
        getConfirmationPreview(boundDraft.id)
      ]);
      if (draft.id !== boundDraft.id || draft.current_revision !== boundDraft.current_revision
        || preview.draft_id !== boundDraft.id || preview.draft_revision !== boundDraft.current_revision) {
        await refreshChangedConfirmation();
        return;
      }
      if (!preview.can_confirm || preview.blockers.length > 0) {
        setSessions((current) => current.map((item) => (
          item.id === session.id && item.creationBinding
            ? {
                ...item,
                draft: { ...item.draft, keywords: preview.resolved_search_terms },
                creationBinding: {
                  ...item.creationBinding,
                  draft,
                  confirmationPreview: preview,
                  confirmationKey: buildConfirmationIdempotencyKey(
                    item.creationBinding.workspaceSessionId,
                    draft.id,
                    draft.current_revision
                  ),
                  error: "当前配置尚不能启动，请根据提示完成调整。"
                }
              }
            : item
        )));
        return;
      }
      const idempotencyKey = buildConfirmationIdempotencyKey(
        binding.workspaceSessionId,
        draft.id,
        draft.current_revision
      );
      const run = await confirmAndQueueInvestigation(draft.id, {
        expectedRevision: boundDraft.current_revision,
        taskSettingsRevision: preview.task_settings_revision ?? 0,
        idempotencyKey
      });
      setSessions((current) => current.map((item) => {
        if (item.id !== session.id || !item.creationBinding) return item;
        const updated = applyWorkspaceRun(item, run);
        return { ...updated, creationBinding: { ...updated.creationBinding!, confirmationKey: idempotencyKey } };
      }));
      pollCreationRun(
        session.id,
        binding.workspaceSessionId,
        run.run_id
      );
    } catch (error) {
      if (error instanceof ApiError && error.status === 409 && !isTaskAdmissionRejection(error.code)) {
        await refreshChangedConfirmation();
      } else {
        const message = error instanceof Error ? error.message : "确认调查失败";
        setSessions((current) => current.map((item) => (
          item.id === session.id && item.creationBinding
            ? {
                ...item,
                creationBinding: { ...item.creationBinding, error: message }
              }
            : item
        )));
      }
    } finally {
      setConfirmingCreationSessionId("");
    }
  };

  useEffect(() => {
    sessions.forEach((session) => {
      const binding = session.creationBinding;
      if (!binding) return;
      const runs = new Map((binding.rounds || []).flatMap((round) => round.run ? [[round.run.run_id, round.run] as const] : []));
      if (binding.run) runs.set(binding.run.run_id, binding.run);
      for (const run of runs.values()) {
        if (shouldPollInvestigationRun(run)) pollCreationRun(session.id, binding.workspaceSessionId, run.run_id);
      }
    });
  }, [sessions]);

  // Start execution. Creation-bound sessions always confirm through M3.
  const handleStartAgentExecution = () => {
    if (activeSession.creationBinding) {
      void confirmCreationInvestigation();
      return;
    }
    updateActiveSession((session) => {
      const hasExecutionMessage = session.messages.some((message) => message.type === "agent_collaboration");
      return {
        ...session,
        status: "研判中",
        draft: {
          ...session.draft,
          status: "已创建",
          confirmed: true
        },
        executionPhase: "collection_waking",
        messages: hasExecutionMessage
          ? session.messages
          : [
              ...session.messages,
              {
                id: `msg-agent-${Date.now()}`,
                sender: "assistant",
                timestamp: new Date().toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" }),
                type: "agent_collaboration"
              }
            ]
      };
    });
  };

  const attachPublishedReport = async (
    sessionId: string,
    taskId: string,
    reportVersionId = "",
    workspaceSessionId = "",
    runId = ""
  ) => {
    const loadKey = `${sessionId}/${reportVersionId || taskId}`;
    if (loadingPublishedReportsRef.current.has(loadKey) || failedPublishedReportsRef.current.has(loadKey)) return;
    loadingPublishedReportsRef.current.add(loadKey);

    try {
      let selectedReportVersionId = reportVersionId;
      if (!selectedReportVersionId) {
        const versions = await fetchPublishedReportVersions(taskId);
        if (!versions.latest_report_version_id) {
          throw new Error("当前调查任务尚无已发布报告");
        }
        selectedReportVersionId = versions.latest_report_version_id;
      }
      const report = workspaceSessionId && runId
        ? await getInvestigationWorkspacePublishedReport(workspaceSessionId, runId)
        : await fetchPublishedReportVersion(selectedReportVersionId);
      if (reportVersionId && report.report_version_id !== reportVersionId) {
        throw new Error("发布报告与调查运行不匹配");
      }
      if (taskId && report.task_id !== taskId) {
        throw new Error("发布报告与调查任务不匹配");
      }

      setSessions((current) => current.map((session) => {
        if (session.id !== sessionId) return session;
        if (session.messages.some((message) => message.reportData?.id === report.report_version_id)) return session;
        const placeholder = session.messages.find((message) => message.id === `msg-report-${report.report_version_id}`);
        const reportMessage = {
          ...placeholder,
          occurredAt: report.published_at,
          roundLabel: placeholder?.roundLabel || session.creationBinding?.rounds?.find((round) => round.run?.run_id === runId)?.label,
          reportTarget: { taskId: report.task_id, reportVersionId: report.report_version_id, runId },
          id: `msg-report-${report.report_version_id}`,
          sender: "assistant" as const,
          timestamp: new Date(report.published_at).toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" }),
          type: "report_card" as const,
          reportData: buildPublishedReportSummary(report)
        };
        const hasReportPlaceholder = session.messages.some(
          (message) => message.id === reportMessage.id
        );
        const messages = session.messages.map((message) => message.id === reportMessage.id ? reportMessage : message);
        if (!hasReportPlaceholder) {
          // Insert the new event without reordering live messages that have no server timestamp yet.
          const next = session.creationBinding ? messages.findIndex((message) =>
            Date.parse(message.occurredAt || "") > Date.parse(report.published_at)) : -1;
          messages.splice(next < 0 ? messages.length : next, 0, reportMessage);
        }
        // Historical reports never replace the active draft or the latest report binding.
        if (session.creationBinding && session.creationBinding.run?.run_id !== runId) return { ...session, messages };
        const pendingReportTurn = session.creationBinding?.pendingReportTurn;
        const updatedAtIso = latestSessionTimestamp(
          session.updatedAtIso,
          report.published_at
        );
        return {
          ...session,
          title: report.presentation.title,
          status: "报告已生成",
          updatedAt: formatSessionTimestamp(updatedAtIso),
          updatedAtIso,
          draft: {
            ...session.draft,
            status: "报告已生成",
            confirmed: true
          },
          executionPhase: "completed",
          executionProgress: 100,
          messages,
          creationBinding: session.creationBinding
            ? { ...session.creationBinding, pendingReportTurn: undefined }
            : session.creationBinding,
          reportBinding: {
            reportVersionId: report.report_version_id,
            reportId: report.report_id,
            taskId: report.task_id,
            versionNumber: report.version_number,
            publishedAt: report.published_at,
            pendingTurn: pendingReportTurn
              ? {
                  turnId: pendingReportTurn.turnId,
                  clientMessageId: pendingReportTurn.clientMessageId,
                  stage: pendingReportTurn.stage,
                  afterSequence: Math.max(
                    pendingReportTurn.activityEvents?.[
                      pendingReportTurn.activityEvents.length - 1
                    ]?.sequence || 0,
                    pendingReportTurn.answerDraft?.event_sequence || 0
                  ),
                  activityEvents: pendingReportTurn.activityEvents,
                  answerDraft: pendingReportTurn.answerDraft
                }
              : undefined
          }
        };
      }));
    } catch (error) {
      failedPublishedReportsRef.current.add(loadKey);
      console.error("Failed to attach published report to investigation", error);
      setSessions((current) => current.map((session) => (
        session.id === sessionId
          ? {
              ...session,
              messages: [
                ...session.messages,
                {
                  id: `msg-report-error-${Date.now()}`,
                  sender: "assistant",
                  timestamp: new Date().toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" }),
                  content: "调查任务已经完成，但发布报告暂时无法载入。请稍后重新打开本会话。"
                }
              ]
            }
          : session
      )));
    } finally {
      loadingPublishedReportsRef.current.delete(loadKey);
    }
  };

  useEffect(() => {
    sessions.forEach((session) => {
      const binding = session.creationBinding;
      if (!binding) return;
      const runs = new Map((binding.rounds || []).flatMap((round) => round.run ? [[round.run.run_id, round.run] as const] : []));
      if (binding.run) runs.set(binding.run.run_id, binding.run);
      for (const run of runs.values()) {
        if (run.status !== "PUBLISHED" || !run.report_version_id
          || session.messages.some((message) => message.reportData?.id === run.report_version_id)) continue;
        void attachPublishedReport(session.id, run.job_id, run.report_version_id, binding.workspaceSessionId, run.run_id);
      }
    });
  }, [sessions]);

  // Handle phase changes during animation
  const handlePhaseChange = (phase: AgentExecutionPhase) => {
    if (activeSession.creationBinding) return;
    if (
      phase === "completed"
      && activeSession.status !== "报告已生成"
      && activeSession.draft.reportSourceTaskId
    ) {
      const sessionId = activeSession.id;
      const taskId = activeSession.draft.reportSourceTaskId;
      updateActiveSession((session) => ({
        ...session,
        executionPhase: "completed",
        executionProgress: 100
      }));
      void attachPublishedReport(sessionId, taskId);
      return;
    }

    updateActiveSession((session) => {
      if (phase === "completed" && session.status !== "报告已生成") {
        return {
          ...session,
          status: "报告已生成",
          executionPhase: "completed",
          messages: [
            ...session.messages,
            {
              id: `msg-report-${Date.now()}`,
              sender: "assistant",
              timestamp: new Date().toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" }),
              type: "report_card",
              reportData: buildReportSummary(session)
            }
          ]
        };
      }
      return {
        ...session,
        executionPhase: phase
      };
    });
  };

  const continueCreationTurn = async (
    uiSessionId: string,
    turnId: string,
    resumeAttempted = false
  ) => {
    if (pendingTurnControllersRef.current.has(turnId)) return;
    const controller = new AbortController();
    pendingTurnControllersRef.current.set(turnId, controller);
    setSendingMessageSessionId(uiSessionId);
    const handleCreationEvent = (event: import("../../types/investigations").InvestigationTurnEvent) => {
      setSessions((current) => current.map((item) => (
        item.id === uiSessionId && item.creationBinding
          ? {
              ...item,
              creationBinding: { ...item.creationBinding, pendingTurnStage: event.stage }
            }
          : item
      )));
    };
    const handleCreationActivity = (event: import("../../types/investigations").InvestigationActivityEvent) => {
      setSessions((current) => current.map((item) => (
        item.id === uiSessionId
        && item.creationBinding?.pendingTurnId === turnId
          ? {
              ...item,
              creationBinding: {
                ...item.creationBinding,
                pendingActivityEvents: mergeInvestigationActivityEvent(
                  item.creationBinding.pendingActivityEvents,
                  event
                )
              }
            }
          : item
      )));
    };
    const handleCreationAnswerDelta = (event: import("../../types/investigations").InvestigationAnswerDeltaEvent) => {
      setSessions((current) => current.map((item) => (
        item.id === uiSessionId
        && item.creationBinding?.pendingTurnId === turnId
          ? {
              ...item,
              creationBinding: {
                ...item.creationBinding,
                pendingAnswerDraft: mergeInvestigationAnswerDelta(
                  item.creationBinding.pendingAnswerDraft,
                  event
                )
              }
            }
          : item
      )));
    };
    const handleCreationAnswerReset = (event: import("../../types/investigations").InvestigationAnswerResetEvent) => {
      setSessions((current) => current.map((item) => (
        item.id === uiSessionId
        && item.creationBinding?.pendingTurnId === turnId
          ? {
              ...item,
              creationBinding: {
                ...item.creationBinding,
                pendingAnswerDraft: applyInvestigationAnswerReset(
                  item.creationBinding.pendingAnswerDraft,
                  event
                )
              }
            }
          : item
      )));
    };
    try {
      let result = await waitForInvestigationCreationTurn(turnId, {
        signal: controller.signal,
        onEvent: handleCreationEvent,
        onActivity: handleCreationActivity,
        onAnswerDelta: handleCreationAnswerDelta,
        onAnswerReset: handleCreationAnswerReset
      });
      if (result.status === "interrupted" && result.retryable && !resumeAttempted) {
        setSessions((current) => current.map((item) => (
          item.id === uiSessionId && item.creationBinding
            ? {
                ...item,
                creationBinding: {
                  ...item.creationBinding,
                  resumeAttempted: true
                }
              }
            : item
        )));
        await resumeInvestigationCreationTurn(turnId);
        result = await waitForInvestigationCreationTurn(turnId, {
          signal: controller.signal,
          afterSequence: result.event_sequence || 0,
          resumeReplay: !result.event_sequence,
          onEvent: handleCreationEvent,
          onActivity: handleCreationActivity,
          onAnswerDelta: handleCreationAnswerDelta,
          onAnswerReset: handleCreationAnswerReset
        });
      }
      const answer = result.status === "completed"
        ? result.answer.trim()
        : result.safe_message.trim();
      if (!answer) throw new Error("调查方案生成未返回可展示结果");
      if (result.artifact) {
        const currentState = await getInvestigationWorkspaceState(uiSessionId);
        const restored = restoreInvestigationWorkspace(currentState);
        setSessions((current) => current.map((item) => {
          if (item.id !== uiSessionId) return item;
          return {
            ...restored,
            messages: insertActivityTimelineBeforeLatestAssistant(
              restored.messages,
              turnId,
              item.creationBinding?.pendingActivityEvents
            )
          };
        }));
      } else {
        setSessions((current) => current.map((item) => (
          item.id === uiSessionId && item.creationBinding
            ? {
                ...item,
                updatedAt: formatSessionTimestamp(result.updated_at),
                updatedAtIso: result.updated_at,
                messages: [
                  ...item.messages,
                  ...activityTimelineMessages(
                    turnId,
                    item.creationBinding.pendingActivityEvents
                  ),
                  {
                    id: `msg-answer-${turnId}`,
                    sender: "assistant",
                    timestamp: new Date().toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" }),
                    content: presentCreationAssistantContent(answer),
                    type: "text"
                  }
                ],
                creationBinding: {
                  ...item.creationBinding,
                  pendingTurnId: undefined,
                  pendingTurnStage: undefined,
                  pendingActivityEvents: undefined,
                  pendingAnswerDraft: undefined,
                  resumeAttempted: undefined,
                  error: result.status === "completed" ? undefined : answer
                }
              }
            : item
        )));
      }
    } catch (error) {
      const message = error instanceof Error ? error.message : "调查方案生成失败";
      setSessions((current) => current.map((item) => (
        item.id === uiSessionId && item.creationBinding
          ? {
              ...item,
              messages: [
                ...item.messages,
                ...activityTimelineMessages(
                  turnId,
                  item.creationBinding.pendingActivityEvents
                ),
                {
                  id: `msg-creation-error-${turnId}`,
                  sender: "assistant",
                  timestamp: new Date().toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" }),
                  content: presentCreationAssistantContent(message),
                  type: "text"
                }
              ],
              creationBinding: {
                ...item.creationBinding,
                pendingTurnId: undefined,
                pendingTurnStage: undefined,
                pendingActivityEvents: undefined,
                pendingAnswerDraft: undefined,
                resumeAttempted: undefined,
                error: message
              }
            }
          : item
      )));
    } finally {
      pendingTurnControllersRef.current.delete(turnId);
      setSendingMessageSessionId((current) => current === uiSessionId ? "" : current);
    }
  };

  useEffect(() => {
    sessions.forEach((session) => {
      const pendingTurnId = session.creationBinding?.pendingTurnId;
      if (!pendingTurnId || pendingTurnControllersRef.current.has(pendingTurnId)) return;
      void continueCreationTurn(
        session.id,
        pendingTurnId,
        Boolean(session.creationBinding?.resumeAttempted)
      );
    });
  }, [sessions]);

  // Keep admission shared by the composer and callback; a rejected send retains its draft.
  const getSendBlockedReason = () => {
    if (activeSession.status === "读取异常") return "当前会话暂时无法读取，请刷新后重试。";
    if (sendingMessageSessionId) return sendingMessageSessionId === activeSession.id
      ? "当前会话正在处理，请稍后发送。" : "另一个会话正在处理，请等待完成后发送。";
    if (activeSession.creationBinding) {
      if (activeSession.creationBinding.pendingTurnId) return "当前会话正在处理，请稍后发送。";
      if (relevanceSaveRef.current || savingRelevanceSessionId) return savingRelevanceSessionId === activeSession.id
        ? "正在保存调查范围，请稍后发送。" : "另一个会话正在保存调查范围，请稍后发送。";
    }
    return "";
  };
  const sendBlockedReason = getSendBlockedReason();

  // User sends text in input box
  const handleSendMessage = (text: string): boolean | Promise<boolean> => {
    const pending = uploads.get(activeSession.creationBinding?.workspaceSessionId || activeSession.id);
    if ((!text.trim() && !pending.length) || pending.some(item => item.status !== "ready") || getSendBlockedReason() || sendAdmissionRef.current) return false;
    const nowTime = new Date().toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" });

    if (activeSession.reportBinding && !activeSession.creationBinding?.resourceContinuityEnabled) {
      const clientMessageId = createClientMessageId(activeSession.id);
      const session = activeSession;
      setSendingMessageSessionId(session.id);
      setSessions((current) => current.map((item) => (
        item.id === session.id
          ? {
              ...item,
              messages: [
                ...item.messages,
                {
                  id: `msg-question-${clientMessageId}`,
                  sender: "user",
                  timestamp: nowTime,
                  content: text
                }
              ]
            }
          : item
      )));
      void sendPublishedReportQuestion(session, text, clientMessageId);
      return true;
    }

    if (activeSession.creationBinding) {
      const session = activeSession;
      const creationBinding = activeSession.creationBinding;
      const attachments = pending.flatMap(item => item.attachment ? [item.attachment] : []);
      const payload = JSON.stringify([text, attachments.map(item => item.id)]);
      const previousAttempt = sendAttempts.current.get(session.id);
      const clientMessageId = previousAttempt?.payload === payload ? previousAttempt.clientMessageId : createClientMessageId(session.id);
      sendAttempts.current.set(session.id, { payload, clientMessageId });
      const admissionToken = `${session.id}/${clientMessageId}`;
      sendAdmissionRef.current = admissionToken;
      const generation = composerGeneration.current;
      const current = () => composerMounted.current && composerGeneration.current === generation && !deletedSessionIdsRef.current.has(session.id);
      setSendingMessageSessionId(session.id);
      setSessions((current) => current.map((item) => (
        item.id === session.id
          ? {
              ...item,
              messages: [
                ...item.messages.filter(message => message.id !== `msg-question-${clientMessageId}` && message.id !== `msg-creation-send-error-${clientMessageId}`),
                {
                  id: `msg-question-${clientMessageId}`,
                  sender: "user",
                  timestamp: nowTime,
                  content: text,
                  attachments
                }
              ],
              creationBinding: item.creationBinding
                ? { ...item.creationBinding, error: undefined }
                : item.creationBinding
            }
          : item
      )));
      return sendInvestigationCreationTurn(
        creationBinding.workspaceSessionId,
        { clientMessageId, content: text, attachmentIds: attachments.map(item => item.id) }
      ).then((accepted) => {
        if (!current()) return false;
        uploads.remove(pending.map(item => item.key));
        composerDrafts.current.delete(session.id);
        sendAttempts.current.delete(session.id);
        setSessions((current) => current.map((item) => (
          item.id === session.id && item.creationBinding
            ? {
                ...item,
                updatedAt: "刚刚",
                updatedAtIso: accepted.updated_at,
                creationBinding: {
                  ...item.creationBinding,
                  pendingTurnId: accepted.turn_id,
                  pendingTurnStage: "accepted",
                  pendingActivityEvents: [],
                  pendingAnswerDraft: undefined,
                  resumeAttempted: false
                }
              }
            : item
        )));
        void continueCreationTurn(session.id, accepted.turn_id);
        return true;
      }).catch((error) => {
        if (!current()) return false;
        const message = error instanceof Error ? error.message : "调查方案请求失败";
        setSessions((current) => current.map((item) => (
          item.id === session.id && item.creationBinding
            ? {
                ...item,
                messages: [
                  ...item.messages.filter(message => message.id !== `msg-question-${clientMessageId}` && message.id !== `msg-creation-send-error-${clientMessageId}`),
                  {
                    id: `msg-creation-send-error-${clientMessageId}`,
                    sender: "assistant",
                    timestamp: nowTime,
                    content: presentCreationAssistantContent(message),
                    type: "text"
                  }
                ],
                creationBinding: { ...item.creationBinding, error: message }
              }
            : item
        )));
        setSendingMessageSessionId("");
        return false;
      }).finally(() => { if (sendAdmissionRef.current === admissionToken) sendAdmissionRef.current = null; });
    }

    // Check if in blank state
    if (activeSession.messages.length === 0) {
      if (
        !text.includes("世界杯")
        && (text.includes("博彩赌博") || text.includes("赌博类") || (text.includes("抖音") && text.includes("博彩")))
      ) {
        updateActiveSession((session) => ({
          ...session,
          title: "抖音平台博彩赌博类内容风险调查",
          draft: {
            ...session.draft,
            taskName: "博彩赌博类帖子分析任务",
            subject: "抖音平台博彩赌博类内容风险",
            platforms: ["dy"],
            matchedRuleSet: "赌博博彩审核规则",
            analysisPlanName: "博彩引流综合研判方案",
            ruleSetDescription: "结合正文、OCR、语音转写、画面与评论证据，识别博彩招募、盘口推广、资金结算和外部导流风险。",
            scopeDescription: "围绕抖音平台博彩赌博类内容开展采集、证据分析与风险研判。",
            reportSourceTaskId: GAMBLING_REPORT_DEMO_TASK_ID,
            status: "配置中",
            confirmed: false,
            keywords: [
              "跑分",
              "BC 上分 下分",
              "首充 彩金 返水",
              "导师 带单 计划",
              "盘口 赔率 下注",
              "棋牌 真人 娱乐城",
              "代理 招商"
            ]
          },
          messages: [
            { id: `msg-u-${Date.now()}`, sender: "user", timestamp: nowTime, content: text },
            {
              id: `msg-a-${Date.now()}`,
              sender: "assistant",
              timestamp: nowTime,
              type: "task_proposal",
              content: "已识别为‘抖音平台博彩赌博类内容风险调查任务’。系统已根据调查主题生成本次搜索词，并匹配‘博彩引流综合研判方案’。抖音平台已选中，你可以继续调整后生成任务配置。",
              proposalData: {
                taskName: "博彩赌博类帖子分析任务",
                taskType: "平台话题采集",
                subject: "抖音平台博彩赌博类内容风险",
                matchedRuleSet: "赌博博彩审核规则",
                ruleSetDescription: "结合正文、OCR、语音转写、画面与评论证据，识别博彩招募、盘口推广、资金结算和外部导流风险。",
                keywordsNotice: "本次使用面向博彩招募、盘口和资金导流场景的专题搜索词。",
                platformsSelected: ["dy"],
                platformsConfirmed: false,
                interactionMode: "platform-selection"
              }
            }
          ]
        }));
        return true;
      }

      if (text.includes("世界杯") || text.includes("博彩") || text.includes("赌球")) {
        // Trigger World Cup flow in this session
        updateActiveSession((s) => ({
          ...s,
          title: "世界杯博彩专题调查",
          draft: {
            ...s.draft,
            taskName: "世界杯博彩专题采集与分析",
            subject: "世界杯博彩",
            platforms: [],
            matchedRuleSet: "赌博博彩审核规则",
            ruleSetDescription: "用于抓取后的博彩黑话、引流行为和风险线索识别，不会扩大本次采集范围。",
            analysisPlanName: "博彩引流综合研判方案",
            scopeDescription: "采集范围使用系统默认值；如需调整时间范围或采集数量，可进入高级配置。",
            status: "配置中",
            confirmed: false,
            keywords: ["世界杯赌球", "世界杯博彩", "世界杯下注", "世界杯外围", "世界杯足球盘", "世界杯比分盘", "世界杯滚球"]
          },
          messages: [
            { id: `msg-u-${Date.now()}`, sender: "user", timestamp: nowTime, content: text },
            {
              id: `msg-a-${Date.now()}`,
              sender: "assistant",
              timestamp: nowTime,
              type: "task_proposal",
              content: "已识别为‘世界杯博彩专题采集与分析任务’。现有博彩词库主要用于通用博彩黑话识别，缺少世界杯赛事场景的精准检索词，因此为本次任务生成了一组专题搜索词。\n\n这些词只用于本次采集，不会写入现有词库；抓取后推荐使用‘博彩引流综合研判方案’进行分析。请选择采集平台。",
              proposalData: {
                taskName: "世界杯博彩专题采集与分析",
                taskType: "平台话题采集",
                subject: "世界杯博彩",
                matchedRuleSet: "赌博博彩审核规则",
                ruleSetDescription: "用于抓取后的博彩黑话、引流行为和风险线索识别，不会扩大本次采集范围。",
                platformsSelected: [],
                platformsConfirmed: false,
                interactionMode: "platform-selection"
              }
            }
          ]
        }));
        return true;
      }

      if (text.includes("维汉") || text.includes("通婚") || text.includes("民族")) {
        // Trigger the ethnic-relations demo flow. No backend request is issued.
        updateActiveSession((s) => ({
          ...s,
          title: "维汉民族关系专项调查",
          draft: {
            ...s.draft,
            taskName: "维汉民族关系专项调查",
            subject: "维汉民族关系",
            platforms: [],
            matchedRuleSet: "民族意识形态审核规则",
            analysisPlanName: "维汉民族关系专题研判方案",
            ruleSetDescription: "结合原帖、维吾尔语译文与评论上下文，识别民族刻板印象、侮辱歧视、排斥通婚和煽动对立等风险表达。",
            scopeDescription: "围绕维汉婚恋、家庭互动与相关评论争议开展专题采集。",
            status: "配置中",
            confirmed: false,
            keywords: ["维汉通婚", "维汉夫妻", "新疆姑娘汉族小伙", "跨民族婚姻", "民族婚恋", "维汉家庭", "通婚争议", "民族刻板印象"]
          },
          messages: [
            { id: `msg-u-${Date.now()}`, sender: "user", timestamp: nowTime, content: text },
            {
              id: `msg-a-${Date.now()}`,
              sender: "assistant",
              timestamp: nowTime,
              type: "task_proposal",
              content: "已识别为‘维汉民族关系专项调查任务’。现有民族宗教涉敏词库主要用于通用民族关系风险识别，缺少维汉婚恋、家庭互动与评论争议场景的精准检索词，因此为本次任务生成了一组专题搜索词。\n\n这些词仅用于本次采集；抓取后推荐使用‘维汉民族关系专题研判方案’。请选择采集平台。",
              proposalData: {
                taskName: "维汉民族关系专项调查",
                taskType: "平台话题采集",
                subject: "维汉民族关系",
                matchedRuleSet: "民族意识形态审核规则",
                ruleSetDescription: "结合原帖、维吾尔语译文与评论上下文，识别民族刻板印象、侮辱歧视、排斥通婚和煽动对立等风险表达。",
                keywordsNotice: "现有民族宗教涉敏词库缺少维汉婚恋与家庭互动场景的精准检索词，建议本次使用 8 个专题搜索词。",
                platformsSelected: [],
                platformsConfirmed: false,
                interactionMode: "platform-selection"
              }
            }
          ]
        }));
        return true;
      }

      // Default response
      updateActiveSession((s) => ({
        ...s,
        messages: [
          { id: `msg-u-${Date.now()}`, sender: "user", timestamp: nowTime, content: text },
          {
            id: `msg-a-${Date.now()}`,
            sender: "assistant",
            timestamp: nowTime,
            content: "已收到您的调查需求。您可以点击上方推荐场景示例（如「抖音博彩赌博内容风险调查」或「维汉通婚讨论调查」），快速开启完整的 4-Agent 协同研判与数据穿透体验。"
          }
        ]
      }));
      return true;
    }

    // Default response for continuing QA after report or in existing session
    let responseContent = "已收到您的进一步追问。系统已完成数据检索与证据固化。";
    let groundingItems: GroundingItem[] | undefined;
    let groundingMode: "compact" | "expanded" | undefined;
    if (isEthnicRelationsSession(activeSession) && activeSession.status === "报告已生成") {
      const reply = buildEthnicRelationsReply(text);
      responseContent = reply.content;
      groundingItems = reply.groundingItems;
      groundingMode = reply.groundingMode;
    } else if (text.includes("重点作者") || text.includes("账号")) {
      responseContent = isEthnicRelationsSession(activeSession)
        ? "四个重点对象下共有 7,450 个去重互动账号，其中 131 个账号跨至少两个对象评论。现有风险评论账号均未跨对象出现，因此这些交叉互动更符合共同受众特征，暂不认定为关联网络。"
        : "这 8 个重点作者候选主要集中在抖音与小红书平台，其中 3 个账号存在跨平台同名引流现象。建议点击‘查看重点作者’或发起进一步主页穿透。";
    }

    updateActiveSession((s) => ({
      ...s,
      messages: [
        ...s.messages,
        { id: `msg-u-${Date.now()}`, sender: "user", timestamp: nowTime, content: text },
        {
          id: `msg-a-${Date.now()}`,
          sender: "assistant",
          timestamp: nowTime,
          content: responseContent,
          type: groundingItems?.length ? "grounded_answer" : "text",
          groundingItems,
          groundingMode
        }
      ]
    }));
    return true;
  };

  if (!activeSubView && investigationId?.startsWith("historical-report-") && (
    !historicalWorkspacesLoaded || !sessions.some((session) => session.id === investigationId)
  )) {
    return <main className="inv-workspace-root" role="status">
      <p>{historicalWorkspacesLoaded ? "历史报告暂时无法加载，请刷新重试。" : "正在加载历史报告与会话……"}</p>
    </main>;
  }

  return (
    <div className="inv-workspace-root">
      {/* Column 1: Left Investigation Sidebar */}
      <InvestigationSidebar
        sessions={sortInvestigationSessions(sessions)}
        activeSessionId={activeSessionId}
        onSelectSession={handleSelectSession}
        onNewInvestigation={handleNewInvestigation}
        isCollapsed={isSidebarCollapsed}
        onToggleCollapse={() => setIsSidebarCollapsed((prev) => !prev)}
        onDeleteSession={(id) => {
          const session = sessions.find((item) => item.id === id);
          if (session) { setDeletionNotice(""); setDeleteTarget({ id, title: session.title }); }
        }}
        deletingSessionId={deletingSessionId}
        onRenameSession={handleRenameSession}
        activeSubView={activeSubView}
        onSelectSubView={setActiveSubView}
      />

      {deleteTarget ? <DeleteSessionDialog title={deleteTarget.title} busy={Boolean(deletingSessionId)}
        error={deletionNotice} onCancel={() => { setDeleteTarget(null); setDeletionNotice(""); }}
        onConfirm={() => { void handleDeleteSession(deleteTarget.id); }} /> : null}

      {deletionNotice ? <div role="status" className="inv-deletion-notice">
        <span>{deletionNotice}</span>
        <button type="button" aria-label="关闭删除提示" onClick={() => setDeletionNotice("")}>×</button>
      </div> : null}

      {workspaceCreationError || (workspaceLoadError && !activeSubView) ? <div role="alert" className="inv-deletion-notice">
        <span>{workspaceCreationError || workspaceLoadError}</span>
        {workspaceCreationError ? <>
          <button type="button" onClick={handleNewInvestigation}>重试</button>
          <button type="button" aria-label="关闭新建调查错误" onClick={() => setWorkspaceCreationError("")}>×</button>
        </> : <button type="button" onClick={() => window.location.reload()}>重新加载</button>}
      </div> : null}

      {/* Column 2: Center Content (Either Investigation Chat or Embedded SubView) */}
      {!sessions.length && !activeSubView ? (
        <main className="inv-center-area">
          <header className="inv-center-header"><span>调查工作区</span><InvestigationAccountTools /></header>
          <div className="inv-empty-workspace">
          {isSidebarCollapsed ? <button type="button" className="inv-expand-toggle" aria-label="展开侧栏" onClick={() => setIsSidebarCollapsed(false)}><Menu size={16} /></button> : null}
          <h2>{!workspacesLoaded || !historicalWorkspacesLoaded ? "正在读取调查会话…" : "暂无调查会话"}</h2>
          <p>新建调查后，报告和会话历史会显示在这里。</p>
          <button type="button" className="mt-button mt-button-primary" onClick={handleNewInvestigation}>新建调查</button>
          </div>
        </main>
      ) : activeSubView ? (
        <div style={{ flex: 1, display: "flex", flexDirection: "column", height: "100vh", overflow: "hidden", background: "#f8fafc", minWidth: 0 }}>
          {/* SubView Top Header Bar */}
          <div className="inv-center-header">
            <div style={{ display: "flex", alignItems: "center", gap: "12px" }}>
              {isSidebarCollapsed ? (
                <button
                  type="button"
                  className="inv-expand-toggle"
                  onClick={() => setIsSidebarCollapsed(false)}
                  title="展开侧栏"
                >
                  <Menu size={16} />
                </button>
              ) : null}
              <button
                type="button"
                className="inv-head-btn"
                onClick={() => setActiveSubView(null)}
                style={{ background: "#f1f5f9", color: "#334155" }}
              >
                <ArrowLeft size={14} />
                <span>返回调查对话</span>
              </button>
              <span style={{ color: "#cbd5e1", fontSize: "14px" }}>|</span>
              <span style={{ fontSize: "15px", fontWeight: "800", color: "#0f172a" }}>
                {activeSubView === "users" && "重点用户管理"}
                {activeSubView === "crawler-accounts" && "采集账号管理"}
                {activeSubView === "task-settings" && "采集与分析设置"}
                {activeSubView === "audit-rules" && "审核规则"}
                {activeSubView === "slang-library" && "黑话库"}
                {activeSubView === "tasks" && "监控任务"}
                {activeSubView === "risk" && "风险研判"}
              </span>
            </div>
            <InvestigationAccountTools />
          </div>

          {/* SubView Content Container */}
          <div ref={subViewScrollRef} data-list-scroll style={{ flex: 1, overflowY: "auto" }}>
            {activeSubView === "users" && <FocusUsersPage onInvestigate={openNewWorkspace} />}
            {activeSubView === "crawler-accounts" && <CrawlerAccountsPage />}
            {activeSubView === "task-settings" && <TaskSettingsPage />}
            {(activeSubView === "audit-rules" || activeSubView === "slang-library") && (
              <KnowledgeCenterPage
                key={`${activeSubView}:${ruleSetId || ""}`}
                embedded
                initialRuleSetId={ruleSetId}
                initialTab={activeSubView === "audit-rules" ? "rulesets" : "recall"}
                onBack={() => setActiveSubView(null)}
                onOpenRuleAssistant={() => setActiveSubView(null)}
              />
            )}
            {(activeSubView === "tasks" || activeSubView === "risk") && <Outlet context={{ openProfileInvestigation: openNewWorkspace }} />}
          </div>
        </div>
      ) : (
        <InvestigationCenterArea
          key={`${applicationUser?.id || "anonymous"}:${activeSession.id}`}
          initialInputText={composerDrafts.current.get(activeSession.id)}
          pendingUploads={uploads.items.filter(item => item.sessionId === (activeSession.creationBinding?.workspaceSessionId || activeSession.id))}
          onAddFiles={activeSession.creationBinding && (!activeSession.reportBinding || activeSession.creationBinding.resourceContinuityEnabled) ? files => uploads.add(activeSession.creationBinding!.workspaceSessionId, files) : undefined}
          onRetryUpload={uploads.retry}
          onRemoveUpload={key => uploads.remove([key])}
          onInputTextChange={(text) => {
            composerDrafts.current.set(activeSession.id, text);
          }}
          session={activeSession}
          isSendingMessage={sendingMessageSessionId === activeSession.id}
          sendBlockedReason={sendBlockedReason}
          isSavingRelevanceScope={savingRelevanceSessionId === activeSession.id}
          onSaveRelevanceScope={handleSaveRelevanceScope}
          sendingMessageStage={
            activeSession.reportBinding?.pendingTurn?.stage
            || activeSession.creationBinding?.pendingTurnStage
          }
          isSidebarCollapsed={isSidebarCollapsed}
          onToggleSidebar={() => setIsSidebarCollapsed(false)}
          onUpdateDraftKeywords={handleUpdateDraftKeywords}
          onRunControlAccepted={(runId) => {
            const binding = activeSession.creationBinding;
            const target = runId || binding?.run?.run_id;
            if (binding && target) pollCreationRun(activeSession.id, binding.workspaceSessionId, target);
          }}
          onOpenDraftSnapshot={(message, type) => { setDrawerSnapshot(message); setActiveDrawer(type); }}
          onOpenPublishedReport={(target) => navigate(`/investigation/${encodeURIComponent(target.taskId)}/report?report=${encodeURIComponent(target.reportVersionId)}`)}
          onUpdateDraftPlatforms={handleUpdateDraftPlatforms}
          onGenerateTaskConfig={handleGenerateTaskConfig}
          onStartAgentExecution={handleStartAgentExecution}
          isConfirmingCreation={confirmingCreationSessionId === activeSession.id}
          onPhaseChange={handlePhaseChange}
          onSendMessage={handleSendMessage}
          onOpenDrawer={(type) => {
            setDrawerSnapshot(null);
            if (
              type === "report"
              && (isEthnicRelationsSession(activeSession) || activeSession.reportBinding)
            ) {
              const reportQuery = activeSession.reportBinding
                ? `?report=${encodeURIComponent(activeSession.reportBinding.reportVersionId)}`
                : "";
              navigate(
                `/investigation/${encodeURIComponent(activeSession.id)}/report${reportQuery}`
              );
              return;
            }
            setActiveDrawer(type);
          }}
          onOpenReportSupport={(target) => {
            const search = new URLSearchParams();
            if (target.evidenceId) search.set("evidence", target.evidenceId);
            if (target.sectionId) search.set("section", target.sectionId);
            const query = search.toString();
            navigate(
              `/investigation/${encodeURIComponent(activeSession.id)}/report${query ? `?${query}` : ""}`
            );
          }}
          onExamplePromptSelect={handleSendMessage}
        />
      )}

      {/* Column 3: Right Context Drawer (Overlay/Sliding) */}
      <InvestigationContextDrawer
        isOpen={!activeSubView && activeDrawer !== null}
        geographicRunId={drawerSnapshot ? undefined : activeSession.creationBinding?.run?.run_id}
        type={activeDrawer}
        onClose={() => { setActiveDrawer(null); setDrawerSnapshot(null); }}
        draft={drawerSnapshot?.draftData || activeSession.draft}
        report={activeSession.messages.find((m) => m.type === "report_card")?.reportData}
        evidenceItems={activeSession.messages.find((m) => m.type === "evidence_list")?.evidenceItems}
        activeRuleSet={drawerSnapshot ? undefined : activeRuleSet}
        draftSuggestion={drawerSnapshot ? drawerSnapshot.draftArtifact?.suggestion || undefined : activeSession.creationBinding?.suggestion}
        creationDraft={drawerSnapshot ? undefined : activeSession.creationBinding?.draft}
        confirmationPreview={drawerSnapshot ? drawerSnapshot.confirmationPreview : activeSession.creationBinding?.confirmationPreview}
        onApplyLexicon={handleApplyCreationLexicon}
        onSaveLexicon={handleSaveCreationLexicon}
        canPublishLexicon={true}
      />
    </div>
  );
}
