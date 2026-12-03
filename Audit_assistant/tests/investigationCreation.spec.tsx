import { expect, test } from "@playwright/test";
import { readFileSync } from "node:fs";
import {
  buildConfirmationCardView,
  buildConfirmationIdempotencyKey,
  formatConfirmationBlockerMessage,
  formatCreationErrorMessage,
  parseInvestigationSearchTerms
} from "../src/features/investigation/confirmationView";
import { mapInvestigationRunState } from "../src/features/investigation/investigationRunState";
import {
  loadM3AnalysisRecords,
  mapM3PostToAnalysisRecord,
  mapReportEvidence,
  reportPostDetailPath,
  readRunAnalysisCounts
} from "../src/features/investigation/m3AnalysisRecords";
import { buildDraftSuggestionPlanView } from "../src/features/investigation/InvestigationContextDrawer";
import {
  buildSuggestionAssistantCopy,
  buildSuggestionBlockerLink,
  selectSingleSuggestionPlatform,
} from "../src/features/investigation/suggestionPresentation";
import {
  buildRunProgressItems,
  formatRunFailureMessage
} from "../src/features/investigation/runPresentation";
import {
  buildNewInvestigationWorkspaceSession,
  buildWorkspaceRecoveryErrorSession,
  presentCreationAssistantContent,
  restoreInvestigationWorkspace
} from "../src/features/investigation/workspaceRecovery";
import { ApiError } from "../src/services/apiClient";
import {
  confirmAndQueueInvestigation,
  createInvestigationWorkspace,
  getInvestigationWorkspaceState,
  getInvestigationWorkspace,
  getInvestigationWorkspacePublishedReport,
  generateInvestigationConfirmationPreview,
  listInvestigationWorkspaceMessages,
  resumeInvestigationWorkspaceReportTurn,
  sendInvestigationWorkspaceReportTurn,
  updateInvestigationDraft
} from "../src/services/investigationCreation";
import type { TaskDraft } from "../src/types/investigation";
import type {
  ConfirmationPreview,
  InvestigationDraftConfiguration,
  InvestigationRunProjection,
  InvestigationWorkspaceState,
  PublicInvestigationDraft
} from "../src/types/investigationCreation";

const draft: TaskDraft = {
  taskName: "世界杯博彩引流调查",
  taskType: "风险调查",
  subject: "博彩引流",
  platforms: ["xhs"],
  keywords: ["世界杯博彩"],
  matchedRuleSet: "博彩风险规则",
  ruleSetDescription: "",
  status: "等待确认",
  confirmed: false
};

const preview: ConfirmationPreview = {
  draft_id: "draft-1",
  draft_revision: 3,
  title: "世界杯博彩引流调查",
  objective: "识别世界杯期间的小红书博彩引流",
  mode: "search",
  platform: "xhs",
  resolved_search_terms: ["世界杯博彩", "看球下注"],
  creator_url: "",
  recall_plan: {
    strategy: "temporary_terms",
    lexicon_id: "",
    lexicon_title: "",
    enabled_main_term_count: 0,
    enabled_main_terms: [],
    temporary_terms: ["世界杯博彩", "看球下注"],
    source_lexicon_ids: []
  },
  audit_policy: {
    id: "policy-1",
    name: "博彩引流审核策略",
    description: "",
    published_version: "v1",
    ruleset_revision_id: "ruleset-rev-1",
    ruleset_version: 7,
    domain: "gambling"
  },
  ruleset_revision: {
    id: "ruleset-rev-1",
    ruleset_id: "ruleset-1",
    name: "博彩风险规则",
    domain: "gambling",
    version: 7,
    enabled_rule_count: 4
  },
  max_notes: 1,
  blockers: [],
  can_confirm: true
};

const configuration: InvestigationDraftConfiguration = {
  schema_version: "investigation-draft-config-v3",
  platform: "xhs",
  investigation: {
    mode: "search",
    recall_plan: {
      strategy: "temporary_terms",
      terms: ["世界杯博彩"],
      source_lexicon_ids: []
    }
  },
  audit_policy: null
};

const publicDraft: PublicInvestigationDraft = {
  id: "draft-1",
  status: "DRAFT",
  current_revision: 3,
  title: preview.title,
  objective: preview.objective,
  configuration,
  created_at: "2026-08-28T00:00:00Z",
  updated_at: "2026-08-28T00:01:00Z",
  confirmed_revision: null,
  confirmed_at: ""
};

const suggestion = {
  title: preview.title,
  objective: preview.objective,
  mode: "search" as const,
  creator_url: "",
  platform_options: [
    { id: "dy" as const, name: "抖音", available: true },
    { id: "xhs" as const, name: "小红书", available: true },
    { id: "ks" as const, name: "快手", available: true }
  ],
  selected_platform: "xhs" as const,
  search_terms: ["世界杯博彩", "看球下注"],
  audit_policy: preview.audit_policy,
  ruleset_revision: preview.ruleset_revision,
  recall_lexicons: [{
    id: "lexicon-1",
    title: "博彩引流词库",
    risk_label: "博彩引流",
    enabled_main_term_count: 8,
    runtime_content_hash: "a".repeat(64),
    enabled_main_terms: ["世界杯博彩", "看球下注"],
    available: true
  }]
};

test("temporary approval survives recovery and blocks execution", () => {
  const temporary = {
    strategy: "temporary_ruleset" as const, proposal_id: "proposal-1", proposal_version: 2,
    content_hash: "a".repeat(64), content: { name: "招聘诈骗规则", domain: "招聘诈骗", audit_goal: "招聘收费风险",
      categories: [{ rules: [{ enabled: true }, { enabled: false }] }] }
  };
  const temporaryPreview = { ...preview, ruleset_revision: null, temporary_ruleset: temporary, can_confirm: false,
    blockers: [{ code: "TEMPORARY_RULESET_EXECUTION_UNAVAILABLE", message: "T5 pending",
      resource_type: "", resource_id: "", latest_safe_summary: {}, management_url: "" }] };
  const view = buildConfirmationCardView(draft, temporaryPreview);
  expect(view.ruleSet).toBe("本次使用临时规则：招聘诈骗规则");
  expect(view.canConfirm).toBe(false);
  expect(formatConfirmationBlockerMessage(temporaryPreview.blockers[0].code, "")).toBe("本次使用临时规则，暂不支持启动调查。");
  expect(buildDraftSuggestionPlanView({ ...suggestion, ruleset_revision: null, temporary_ruleset: temporary }))
    .toMatchObject({ ruleSetName: "本次使用临时规则：招聘诈骗规则", ruleSetVersion: 2, enabledRuleCount: 1 });
});

test("authoritative Proposal survives conversation recovery without prose sanitization", () => {
  const text = "助手说明：只有一条。\n\n临时研判规则 · 完整规则快照\n规则数：3\nhttps://example.test <tag> ``` draft_id";
  const state = workspaceState({
    draft_artifact: null,
    messages: [{
      message_id: "actual-assistant", turn_id: "actual-turn", role: "assistant",
      content: text, sequence: 2, created_at: "2026-09-07T00:00:00Z",
      artifact: { artifact_type: "ruleset_proposal_presentation",
        proposal_presentations: [{ assistant_message_id: "actual-assistant", text }] }
    }]
  });
  const restored = restoreInvestigationWorkspace(state);
  expect(restored.messages[0].id).toBe("actual-assistant");
  expect(restored.messages[0].content).toBe(text);
  expect(restored.messages[0].authoritativeProposalPresentation).toBe(true);
  expect(restored.messages[0].type).toBe("text");
});

for (const stage of ["suggestion", "confirmation"] as const) {
  test(`mixed Proposal preserves ${stage} message identity and Draft behavior`, () => {
    const state = workspaceState();
    const artifact = { ...state.draft_artifact!, presentation_stage: stage };
    state.draft_artifact = artifact;
    state.messages = [{ ...state.messages[1], artifact }];
    const before = restoreInvestigationWorkspace(state);
    const text = "完整规则快照 <tag> https://example.test ``` draft_id";
    state.messages[0] = {
      ...state.messages[0], content: text,
      artifact: { ...artifact, proposal_presentations: [{ assistant_message_id: state.messages[0].message_id, text }] }
    };
    const after = restoreInvestigationWorkspace(state);
    expect(after.messages).toHaveLength(1);
    expect(after.messages[0].id).toBe(before.messages[0].id);
    expect(after.messages[0].type).toBe(stage === "suggestion" ? "task_proposal" : "task_confirmation");
    expect(after.messages[0].proposalData).toEqual(before.messages[0].proposalData);
    expect(after.messages[0].content).toBe(text);
    expect(after.messages[0].authoritativeProposalPresentation).toBe(true);
    expect(after.creationBinding).toEqual(before.creationBinding);
    expect(restoreInvestigationWorkspace(JSON.parse(JSON.stringify(state)))).toEqual(after);
  });
}

function workspaceState(
  overrides: Partial<InvestigationWorkspaceState> = {}
): InvestigationWorkspaceState {
  return {
    workspace: {
      workspace_session_id: "investigation-session:workspace-1",
      status: "active",
      created_at: "2026-08-28T00:00:00Z",
      updated_at: "2026-08-28T00:01:00Z"
    },
    messages: [{
      message_id: "message-user-1",
      turn_id: "turn-1",
      role: "user",
      content: "先生成方案，不要开始采集",
      sequence: 1,
      created_at: "2026-08-28T00:00:00Z"
    }, {
      message_id: "message-assistant-1",
      turn_id: "turn-1",
      role: "assistant",
      content: "这段自然语言故意不包含任何可解析的任务字段。",
      artifact: {
        artifact_type: "investigation_draft",
        presentation_stage: "suggestion",
        draft_id: publicDraft.id,
        draft_revision: publicDraft.current_revision,
        draft: publicDraft,
        confirmation_preview: preview,
        suggestion
      },
      sequence: 2,
      created_at: "2026-08-28T00:01:00Z"
    }],
    latest_turn: {
      session_id: "investigation-session:workspace-1",
      turn_id: "turn-1",
      status: "completed",
      stage: "completed",
      answer: "调查方案已生成。",
      safe_message: "",
      retryable: false,
      updated_at: "2026-08-28T00:01:00Z"
    },
    draft_artifact: {
      artifact_type: "investigation_draft",
      presentation_stage: "suggestion",
      draft_id: publicDraft.id,
      draft_revision: publicDraft.current_revision,
      draft: publicDraft,
      confirmation_preview: preview,
      suggestion
    },
    run: null,
    report_messages: [],
    latest_report_turn: null,
    ...overrides
  };
}

function run(status: InvestigationRunProjection["status"], overrides = {}): InvestigationRunProjection {
  return {
    run_id: "run-1",
    draft_id: "draft-1",
    draft_revision: 3,
    status,
    job_id: "job-1",
    crawl_status: "pending",
    analysis_status: "pending",
    task_stats: {},
    audit_results: [],
    report_status: "pending",
    report_version_id: "",
    error_code: "",
    error_message: "",
    created_at: "2026-08-28T00:00:00Z",
    updated_at: "2026-08-28T00:00:00Z",
    started_at: "",
    completed_at: "",
    ...overrides
  };
}

test.beforeEach(() => {
  Object.defineProperty(globalThis, "window", {
    configurable: true,
    value: {
      XHS_AUDIT_API_BASE: "http://api.test",
      location: { origin: "http://ui.test" }
    }
  });
});

test("renders real Draft and ConfirmationPreview fields", () => {
  const view = buildConfirmationCardView(draft, preview);
  expect(view).toMatchObject({
    platform: "小红书",
    objective: preview.objective,
    ruleSet: "博彩风险规则",
    recallStrategy: "本次临时搜索词",
    maxNotes: 1,
    termsOrCreator: "世界杯博彩、看球下注",
    canConfirm: true
  });
  expect(parseInvestigationSearchTerms("世界杯博彩、看球下注，外围盘; 世界杯博彩"))
    .toEqual(["世界杯博彩", "看球下注", "外围盘"]);
});

test("reads the durable creation workspace and public messages", async () => {
  const requestUrls: string[] = [];
  globalThis.fetch = async (input) => {
    const url = String(input);
    requestUrls.push(url);
    const body = url.endsWith("/messages")
      ? [{
          message_id: "message-1",
          turn_id: "turn-1",
          role: "assistant",
          content: "调查方案已生成。",
          artifact: null,
          sequence: 2,
          created_at: "2026-08-28T00:00:00Z"
        }]
      : {
          workspace_session_id: "workspace-1",
          status: "active",
          created_at: "2026-08-28T00:00:00Z",
          updated_at: "2026-08-28T00:00:00Z"
        };
    return new Response(JSON.stringify(body), {
      status: 200,
      headers: { "Content-Type": "application/json" }
    });
  };

  const workspace = await getInvestigationWorkspace("workspace-1");
  const messages = await listInvestigationWorkspaceMessages("workspace-1");
  expect(workspace.workspace_session_id).toBe("workspace-1");
  expect(messages[0]).toMatchObject({ role: "assistant", turn_id: "turn-1" });
  expect(requestUrls).toEqual([
    "http://api.test/api/investigation-workspaces/workspace-1",
    "http://api.test/api/investigation-workspaces/workspace-1/messages"
  ]);
});

test("new investigation uses the backend workspace identity as the route identity", async () => {
  let requestBody = "";
  globalThis.fetch = async (_input, init) => {
    requestBody = String(init?.body || "");
    return new Response(JSON.stringify({
      workspace_session_id: "investigation-session:stable-1",
      status: "active",
      created_at: "2026-08-28T00:00:00Z",
      updated_at: "2026-08-28T00:00:00Z"
    }), { status: 201, headers: { "Content-Type": "application/json" } });
  };
  const workspace = await createInvestigationWorkspace("");
  const session = buildNewInvestigationWorkspaceSession(workspace.workspace_session_id);
  expect(JSON.parse(requestBody)).toEqual({ workspace_key: "" });
  expect(session.id).toBe("investigation-session:stable-1");
  expect(session.creationBinding?.workspaceSessionId).toBe(session.id);
});

test("restores the real suggestion card from structured artifact without parsing assistant text", () => {
  const session = restoreInvestigationWorkspace(workspaceState());
  expect(session.id).toBe("investigation-session:workspace-1");
  expect(session.messages.map((message) => message.id)).toEqual([
    "message-user-1",
    "message-assistant-1"
  ]);
  expect(session.messages[1]).toMatchObject({
    type: "task_proposal",
    proposalData: {
      taskName: preview.title,
      platformsSelected: ["xhs"]
    }
  });
  expect(session.draft.keywords).toEqual(suggestion.search_terms);
  expect(session.draft.recommendedRecallLexicons).toEqual(["博彩引流词库"]);
  expect(session.creationBinding?.presentationStage).toBe("suggestion");
  expect(session.creationBinding?.draft).toEqual(publicDraft);
  expect(session.creationBinding?.confirmationPreview).toEqual(preview);
  expect(session.creationBinding?.confirmationKey).toContain("draft-1:3");
  expect(JSON.stringify(session)).not.toContain("report_session_id");
});

test("binds a recovered current public artifact to the last assistant message", () => {
  const state = workspaceState();
  const session = restoreInvestigationWorkspace(workspaceState({
    messages: state.messages.map((message) => ({ ...message, artifact: null }))
  }));

  expect(session.messages[1]).toMatchObject({
    type: "task_proposal",
    proposalData: {
      taskName: preview.title,
      platformsSelected: ["xhs"]
    }
  });
  expect(session.messages[1].content).toBe(
    "这段自然语言故意不包含任何可解析的任务字段。"
  );
});

test("replaces a legacy suggestion-null message artifact with the current projection", () => {
  const state = workspaceState();
  const legacyMessages = state.messages.map((message) => (
    message.role === "assistant"
      ? {
          ...message,
          artifact: {
            ...state.draft_artifact!,
            suggestion: null
          }
        }
      : message
  ));
  const session = restoreInvestigationWorkspace(workspaceState({
    messages: legacyMessages
  }));

  expect(session.messages[1]).toMatchObject({
    type: "task_proposal",
    proposalData: {
      taskName: preview.title,
      platformsSelected: ["xhs"]
    }
  });
  expect(session.draft.recommendedRecallLexicons).toEqual(["博彩引流词库"]);
});

test("real analysis-plan drawer projects public resources without mock rule details", () => {
  const view = buildDraftSuggestionPlanView(suggestion);

  expect(view).toMatchObject({
    ruleSetName: "博彩风险规则",
    ruleSetVersion: 7,
    recallLexicons: [{ title: "博彩引流词库" }],
    searchTerms: ["世界杯博彩", "看球下注"]
  });
  expect(JSON.stringify(view)).not.toContain("generalExemptions");
  expect(JSON.stringify(view)).not.toContain("categories");
});

test("restores the final confirmation card and selected platform after refresh", () => {
  const state = workspaceState();
  const confirmationArtifact = {
    ...state.draft_artifact!,
    presentation_stage: "confirmation" as const
  };
  const session = restoreInvestigationWorkspace(workspaceState({
    messages: [
      ...state.messages,
      {
        message_id: "message-user-confirmation",
        turn_id: "turn-confirmation",
        role: "user",
        content: "生成任务配置",
        sequence: 3,
        created_at: "2026-08-28T00:02:00Z"
      },
      {
        message_id: "message-assistant-confirmation",
        turn_id: "turn-confirmation",
        role: "assistant",
        content: "配置已生成。",
        artifact: confirmationArtifact,
        sequence: 4,
        created_at: "2026-08-28T00:02:01Z"
      }
    ],
    draft_artifact: confirmationArtifact
  }));

  expect(session.creationBinding?.presentationStage).toBe("confirmation");
  expect(session.messages.at(-1)?.type).toBe("task_confirmation");
  expect(session.draft.platforms).toEqual(["xhs"]);
  expect(session.status).toBe("等待确认");
});

test("restores both recovered suggestion and persisted confirmation artifacts", () => {
  const state = workspaceState();
  const confirmationArtifact = {
    ...state.draft_artifact!,
    presentation_stage: "confirmation" as const
  };
  const messages = [
    ...state.messages.map((message) => ({ ...message, artifact: null })),
    {
      message_id: "message-user-confirmation-recovery",
      turn_id: "turn-confirmation-recovery",
      role: "user" as const,
      content: "生成任务配置",
      sequence: 3,
      created_at: "2026-08-28T00:02:00Z"
    },
    {
      message_id: "message-assistant-confirmation-recovery",
      turn_id: "turn-confirmation-recovery",
      role: "assistant" as const,
      content: "配置已生成。",
      artifact: confirmationArtifact,
      sequence: 4,
      created_at: "2026-08-28T00:02:01Z"
    }
  ];
  const session = restoreInvestigationWorkspace(workspaceState({
    messages,
    draft_artifact: confirmationArtifact
  }));

  expect(session.messages.map((message) => message.type)).toEqual([
    "text",
    "task_proposal",
    "text",
    "task_confirmation"
  ]);
  expect(session.messages[1].proposalData?.platformsConfirmed).toBe(true);
  expect(session.draft.platforms).toEqual(["xhs"]);
});

test("suggestion platform buttons are single-select and contain no Weibo candidate", () => {
  expect(selectSingleSuggestionPlatform("xhs")).toEqual(["xhs"]);
  expect(selectSingleSuggestionPlatform("ks")).toEqual(["ks"]);
  expect(suggestion.platform_options.map((item) => item.id)).toEqual(["dy", "xhs", "ks"]);
  expect(JSON.stringify(suggestion.platform_options)).not.toContain("wb");
});

test("restores a pending Turn without inventing a Draft or a replacement Turn", () => {
  const pending = workspaceState({
    messages: [workspaceState().messages[0]],
    latest_turn: {
      ...workspaceState().latest_turn!,
      status: "running",
      stage: "answering",
      answer: ""
    },
    draft_artifact: null
  });
  const session = restoreInvestigationWorkspace(pending);
  expect(session.creationBinding?.pendingTurnId).toBe("turn-1");
  expect(session.creationBinding?.draft).toBeUndefined();
  expect(session.messages).toHaveLength(1);

  const interrupted = restoreInvestigationWorkspace(workspaceState({
    messages: [workspaceState().messages[0]],
    latest_turn: {
      ...workspaceState().latest_turn!,
      status: "interrupted",
      stage: "interrupted",
      answer: "",
      safe_message: "结果未知，可以安全恢复。",
      retryable: true
    },
    draft_artifact: null
  }));
  expect(interrupted.creationBinding?.pendingTurnId).toBe("turn-1");
  expect(interrupted.creationBinding?.resumeAttempted).toBe(false);
});

test("restores the same confirmed Run and published report version in one workspace", () => {
  const queued = restoreInvestigationWorkspace(workspaceState({ run: run("QUEUED") }));
  expect(queued.creationBinding?.run?.run_id).toBe("run-1");
  expect(queued.executionPhase).toBe("collection_waking");
  const published = restoreInvestigationWorkspace(workspaceState({
    run: run("PUBLISHED", {
      report_status: "published",
      report_version_id: "report-version:published-1"
    })
  }));
  expect(published.id).toBe("investigation-session:workspace-1");
  expect(published.status).toBe("报告已生成");
  expect(published.creationBinding?.run?.report_version_id).toBe("report-version:published-1");
  expect(JSON.stringify(published)).not.toContain("report_session_id");
});

test("restores an audit-completed Run without claiming a generated report", () => {
  const auditCompleted = restoreInvestigationWorkspace(workspaceState({
    run: run("AUDIT_COMPLETED", {
      crawl_status: "completed",
      analysis_status: "completed",
      task_stats: { ingested_count: 1, completed_analysis_count: 1 },
      report_status: "pending"
    })
  }));

  expect(auditCompleted.status).toBe("审核完成");
  expect(auditCompleted.executionProgress).toBe(75);
  expect(auditCompleted.executionPhase).toBe("audit_completed");
  expect(auditCompleted.creationBinding?.run?.report_version_id).toBe("");
});

test("restores report messages and a pending report Turn in the same workspace", () => {
  const published = restoreInvestigationWorkspace(workspaceState({
    run: run("PUBLISHED", {
      report_status: "published",
      report_version_id: "report-version:published-1"
    }),
    report_messages: [{
      message_id: "report-question-1",
      turn_id: "report-turn-1",
      role: "user",
      content: "报告中有哪些主要风险？",
      sequence: 1,
      created_at: "2026-08-28T00:02:00Z"
    }],
    latest_report_turn: {
      turn_id: "report-turn-1",
      status: "running",
      stage: "answering",
      answer: "",
      safe_message: "",
      retryable: false,
      updated_at: "2026-08-28T00:02:00Z"
    },
    report_answer_draft: {
      message_id: "public-answer:" + "a".repeat(32),
      revision: 1,
      text: "正在恢复的报告回答",
      event_sequence: 9
    }
  }));

  expect(published.messages.map((message) => message.id).slice(-2)).toEqual([
    "msg-report-report-version:published-1",
    "report-question-1"
  ]);
  expect(published.creationBinding?.pendingReportTurn).toMatchObject({
    turnId: "report-turn-1",
    question: "报告中有哪些主要风险？",
    stage: "answering",
    resumeAttempted: false,
    answerDraft: {
      revision: 1,
      text: "正在恢复的报告回答",
      event_sequence: 9
    }
  });
  expect(JSON.stringify(published)).not.toContain("report_session_id");
});

test("restores only the latest running creation answer draft", () => {
  const pending = restoreInvestigationWorkspace(workspaceState({
    latest_turn: {
      turn_id: "creation-turn-1",
      status: "running",
      stage: "answering",
      answer: "",
      safe_message: "",
      retryable: false,
      updated_at: "2026-09-17T00:00:00Z"
    },
    creation_answer_draft: {
      message_id: "public-answer:" + "c".repeat(32),
      revision: 2,
      text: "正在恢复的调查建议",
      event_sequence: 11
    }
  }));

  expect(pending.creationBinding).toMatchObject({
    pendingTurnId: "creation-turn-1",
    pendingTurnStage: "answering",
    pendingAnswerDraft: {
      revision: 2,
      text: "正在恢复的调查建议",
      event_sequence: 11
    }
  });
});

test("workspace state API failures stay explicit and never produce a demo fallback", async () => {
  globalThis.fetch = async () => new Response(JSON.stringify({
    detail: "调查工作区不存在"
  }), { status: 404, headers: { "Content-Type": "application/json" } });
  await expect(getInvestigationWorkspaceState("investigation-session:missing"))
    .rejects.toMatchObject<ApiError>({ status: 404 });
  const failed = buildWorkspaceRecoveryErrorSession(
    "investigation-session:missing",
    "调查工作区不存在"
  );
  expect(failed.id).toBe("investigation-session:missing");
  expect(failed.creationBinding?.error).toBe("调查工作区不存在");
  expect(failed.messages[0].content).toBe("当前会话暂时无法读取，请刷新后重试。其他会话仍可正常使用。");
});

test("blockers disable confirmation and expose the management URL", () => {
  const blocked = {
    ...preview,
    audit_policy: null,
    ruleset_revision: null,
    can_confirm: false,
    blockers: [{
      code: "NO_PUBLISHED_RULESET",
      message: "尚无已发布研判规则",
      resource_type: "ruleset",
      resource_id: "",
      latest_safe_summary: {},
      management_url: "/rule-assistant/rulesets?return_to=/investigation"
    }]
  } satisfies ConfirmationPreview;
  const view = buildConfirmationCardView(draft, blocked);
  expect(view.canConfirm).toBe(false);
  expect(view.ruleSet).toBe("尚未绑定");
  expect(view.rulesManagementUrl).toBe(
    "/rule-assistant/rulesets?return_to=/investigation"
  );
  expect(formatConfirmationBlockerMessage(
    blocked.blockers[0].code,
    "A valid published RuleSet must be selected before confirmation."
  )).toBe("当前还没有匹配的已发布研判规则，配置后即可继续。");

  expect(buildSuggestionBlockerLink(blocked)).toEqual({
    label: "去配置研判规则",
    managementUrl: "/rule-assistant/rulesets?return_to=/investigation"
  });
  expect(buildSuggestionAssistantCopy(draft, blocked)).toBe(
    "已根据你的调查主题整理出初步建议。当前还有一项必要配置需要处理，完成后即可继续。"
  );
});

test("creation diagnostics fail closed into user-facing copy", () => {
  expect(presentCreationAssistantContent(
    "| 项目 | 内容 |\n|---|---|\n| Draft ID | investigation-draft:secret |"
  )).toBe("当前操作暂时无法完成，请稍后重试。");
  expect(presentCreationAssistantContent(
    "NO_PUBLISHED_RULESET /rule-assistant/rulesets?return_to=/investigation"
  )).toBe("当前还没有匹配的已发布研判规则，配置后即可继续。");
  expect(formatCreationErrorMessage("RESOURCE_STALE revision conflict")).toBe(
    "配置刚刚发生变化，已载入最新内容，请重新核对。"
  );
  expect(presentCreationAssistantContent("已为本次调查整理好召回词。"))
    .toBe("已为本次调查整理好召回词。");
});

test("creator workspace recovery preserves the homepage URL and carries no search terms", () => {
  const creatorUrl = "https://www.douyin.com/user/MS4wLjABAAAA-valid";
  const creatorDraft: PublicInvestigationDraft = {
    ...publicDraft,
    configuration: {
      ...configuration,
      platform: "dy",
      investigation: { mode: "creator", creator_url: creatorUrl }
    }
  };
  const creatorPreview: ConfirmationPreview = {
    ...preview,
    mode: "creator",
    platform: "dy",
    resolved_search_terms: [],
    creator_url: creatorUrl,
    recall_plan: {
      strategy: "none",
      lexicon_id: "",
      lexicon_title: "",
      enabled_main_term_count: 0,
      enabled_main_terms: [],
      temporary_terms: [],
      source_lexicon_ids: []
    }
  };
  const creatorSuggestion = {
    ...suggestion,
    mode: "creator" as const,
    creator_url: creatorUrl,
    selected_platform: "dy" as const,
    platform_options: [{ id: "dy" as const, name: "抖音", available: true }],
    search_terms: [],
    recall_lexicons: []
  };
  const creatorState = workspaceState({
    draft_artifact: {
      ...workspaceState().draft_artifact!,
      draft: creatorDraft,
      confirmation_preview: creatorPreview,
      suggestion: creatorSuggestion
    },
    messages: workspaceState().messages.map((message) => (
      message.role === "assistant"
        ? {
            ...message,
            artifact: {
              ...workspaceState().draft_artifact!,
              draft: creatorDraft,
              confirmation_preview: creatorPreview,
              suggestion: creatorSuggestion
            }
          }
        : message
    ))
  });
  const restored = restoreInvestigationWorkspace(creatorState);
  expect(restored.draft.taskType).toBe("博主主页采集");
  expect(restored.draft.keywords).toEqual([]);
  expect(restored.creationBinding?.confirmationPreview?.creator_url).toBe(creatorUrl);
  expect(restored.creationBinding?.suggestion?.recall_lexicons).toEqual([]);
});

test("Draft edits use expected_revision and preserve structured 409 errors", async () => {
  const requests: Array<{ url: string; init?: RequestInit }> = [];
  globalThis.fetch = async (input, init) => {
    requests.push({ url: String(input), init });
    return new Response(JSON.stringify({
      detail: {
        code: "RESOURCE_STALE",
        message: "Revision conflict",
        details: { current_revision: 4 }
      }
    }), { status: 409, headers: { "Content-Type": "application/json" } });
  };

  await expect(updateInvestigationDraft("draft-1", {
    expectedRevision: 3,
    title: preview.title,
    objective: preview.objective,
    configuration
  })).rejects.toMatchObject<ApiError>({ status: 409, code: "RESOURCE_STALE" });
  expect(JSON.parse(String(requests[0].init?.body))).toMatchObject({ expected_revision: 3 });
});

test("generate task configuration persists a real workspace confirmation-preview Turn", async () => {
  let requestUrl = "";
  let requestBody = "";
  globalThis.fetch = async (input, init) => {
    requestUrl = String(input);
    requestBody = String(init?.body || "");
    return new Response(JSON.stringify({
      session_id: "investigation-session:workspace-1",
      turn_id: "turn-confirmation-1",
      status: "completed",
      stage: "completed",
      answer: "配置已生成。",
      safe_message: "",
      retryable: false,
      updated_at: "2026-08-28T00:02:00Z",
      artifact: {
        ...workspaceState().draft_artifact,
        presentation_stage: "confirmation"
      }
    }), { status: 200, headers: { "Content-Type": "application/json" } });
  };

  const turn = await generateInvestigationConfirmationPreview(
    "investigation-session:workspace-1",
    {
      clientMessageId: "confirmation-message-1",
      draftId: "draft-1",
      expectedRevision: 3
    }
  );
  expect(requestUrl).toBe(
    "http://api.test/api/investigation-workspaces/"
      + "investigation-session%3Aworkspace-1/confirmation-preview"
  );
  expect(JSON.parse(requestBody)).toEqual({
    client_message_id: "confirmation-message-1",
    draft_id: "draft-1",
    expected_revision: 3
  });
  expect(turn.artifact).toMatchObject({ presentation_stage: "confirmation" });
});

test("confirmation is explicit and reuses the caller's idempotency key", async () => {
  const requests: RequestInit[] = [];
  globalThis.fetch = async (_input, init) => {
    requests.push(init || {});
    return new Response(JSON.stringify(run("QUEUED")), {
      status: 200,
      headers: { "Content-Type": "application/json" }
    });
  };
  const key = buildConfirmationIdempotencyKey("workspace-1", "draft-1", 3);
  await confirmAndQueueInvestigation("draft-1", { expectedRevision: 3, idempotencyKey: key });
  await confirmAndQueueInvestigation("draft-1", { expectedRevision: 3, idempotencyKey: key });
  for (const request of requests) {
    expect(JSON.parse(String(request.body))).toMatchObject({ expected_revision: 3, confirmed: true });
    expect(new Headers(request.headers).get("Idempotency-Key")).toBe(key);
  }
  expect(buildConfirmationIdempotencyKey("workspace-1", "draft-1", 4)).not.toBe(key);
});

test("maps only real Run projection states, including parallel crawl and analysis", () => {
  expect(mapInvestigationRunState(run("QUEUED"))).toMatchObject({
    phase: "collection_waking", step: 1, activity: "queued"
  });
  expect(mapInvestigationRunState(run("RUNNING", {
    crawl_status: "running", analysis_status: "pending"
  }))).toMatchObject({ phase: "collection_working", step: 1, activity: "running" });
  expect(mapInvestigationRunState(run("RUNNING", {
    crawl_status: "running", analysis_status: "running"
  }))).toMatchObject({ phase: "evidence_working", step: 2, activity: "running" });
  expect(mapInvestigationRunState(run("RUNNING", {
    crawl_status: "completed", analysis_status: "pending"
  }))).toMatchObject({ phase: "evidence_handoff", step: 2, activity: "queued" });
  expect(mapInvestigationRunState(run("RUNNING", {
    crawl_status: "completed", analysis_status: "completed"
  }))).toMatchObject({ phase: "audit_completed", step: 3, activity: "queued" });
  expect(mapInvestigationRunState(run("AUDIT_COMPLETED", {
    crawl_status: "completed", analysis_status: "completed"
  }))).toMatchObject({
    phase: "audit_completed",
    label: "审核完成",
    step: 3,
    activity: "completed",
    terminal: "completed"
  });
  expect(mapInvestigationRunState(run("REPORT_GENERATING"))).toMatchObject({
    phase: "report_generating", step: 4, activity: "running"
  });
  expect(mapInvestigationRunState(run("PUBLISHED", {
    report_status: "published", report_version_id: "report-version-1"
  }))).toMatchObject({ phase: "completed", terminal: "published", activity: "completed" });
  expect(mapInvestigationRunState(run("FAILED"))).toMatchObject({ terminal: "failed", activity: "stopped" });
  expect(mapInvestigationRunState(run("INTERRUPTED"))).toMatchObject({ terminal: "interrupted", activity: "stopped" });
  expect(mapInvestigationRunState(run("RUNNING", {
    crawl_status: "completed", analysis_status: "paused"
  }))).toMatchObject({ terminal: "paused", activity: "stopped" });
});

test("maps one real report post and its five-category Evidence without invented task output ids", () => {
  const evidence = [
    ["post_text", "文本"],
    ["ocr", "画面文字"],
    ["asr_audio", "音频"],
    ["comment_text", "评论"],
    ["visual_frame", "视觉"]
  ].map(([evidence_type, original_text], index) => ({
    evidence_ref: `evidence-${index + 1}`,
    post_ref: "post-1",
    audit_finding_ref: "finding-1",
    support_type: "direct" as const,
    evidence_type,
    original_text,
    translated_text: index === 2 ? "中文音频译文" : "",
    summary: `真实命中解释 ${index + 1}`
  }));
  const record = mapM3PostToAnalysisRecord({
    post: {
      post_ref: "post-1",
      title: "真实采集内容",
      content_summary: "真实分析摘要",
      author_display_name: "真实作者",
      audit_finding_ref: "finding-1",
      decision: "reject",
      risk_level: "high",
      audit_summary: "真实研判结论",
      investigation_finding_refs: ["finding-1"],
      direct_evidence: evidence
    },
    itemNumber: 1,
    platform: "小红书",
    analyzedAt: "2026-08-30 23:00",
    reportVersionId: "report-version-1"
  });
  expect(record).toMatchObject({
    source: "m3-report",
    itemNumber: 1,
    riskLabel: "高风险",
    summary: "真实分析摘要",
    conclusion: "真实研判结论",
    reportVersionId: "report-version-1",
    postRef: "post-1",
    findingRef: "finding-1",
    evidenceCounts: { text: 1, ocr: 1, asr: 1, comment: 1, vision: 1 }
  });
  expect(record.taskId).toBeUndefined();
  expect(record.outputId).toBeUndefined();
  expect(record.decisionLabel).toBe("拒绝");
  expect(reportPostDetailPath("workspace-1", { ...record, findingRef: undefined, keyEvidence: [] }))
    .toBe("/investigation/workspace-1/report/evidence?report=report-version-1&view=posts&post_ref=post-1");
  expect(mapReportEvidence(evidence[2])).toMatchObject({
    type: "asr", translation: "中文音频译文", explanation: "真实命中解释 3"
  });
});

test("analysis progress counts come only from Run task statistics", () => {
  expect(readRunAnalysisCounts(run("RUNNING", {
    task_stats: {
      ingested_count: 1,
      completed_analysis_count: 1,
      batch_item_count: 10,
      total: 20
    }
  }))).toEqual({ completedCount: 1, totalCount: 1, isComplete: false });
  expect(readRunAnalysisCounts(run("RUNNING", { task_stats: {} })))
    .toEqual({ completedCount: 0, totalCount: 0, isComplete: false });
});

test("analysis progress uses the planned post count until collection finishes", () => {
  const collecting = { crawl_status: "running" };
  expect(readRunAnalysisCounts(run("RUNNING", {
    ...collecting,
    task_stats: { planned_count: 7, ingested_count: 6, completed_analysis_count: 6 }
  }))).toEqual({ completedCount: 6, totalCount: 7, isComplete: false });
  expect(readRunAnalysisCounts(run("RUNNING", {
    ...collecting,
    task_stats: { planned_count: 7, ingested_count: 0, completed_analysis_count: 0 }
  }))).toEqual({ completedCount: 0, totalCount: 7, isComplete: false });
  expect(readRunAnalysisCounts(run("RUNNING", {
    crawl_status: "completed",
    task_stats: { planned_count: 7, ingested_count: 6, completed_analysis_count: 6 }
  }))).toEqual({ completedCount: 6, totalCount: 6, isComplete: true });
  expect(readRunAnalysisCounts(run("AUDIT_COMPLETED", {
    crawl_status: "completed",
    task_stats: { planned_count: 7, ingested_count: 5, completed_analysis_count: 5 }
  }))).toEqual({ completedCount: 5, totalCount: 5, isComplete: true });
  expect(readRunAnalysisCounts(run("RUNNING", {
    crawl_status: "completed",
    task_stats: { planned_count: 7, ingested_count: 5, completed_analysis_count: 4 }
  }))).toEqual({ completedCount: 4, totalCount: 5, isComplete: false });
});

test("analysis progress keeps the planned denominator while collection can still resume", () => {
  const stats = { planned_count: 7, ingested_count: 3, completed_analysis_count: 3 };
  const unfinished = { completedCount: 3, totalCount: 7, isComplete: false };
  // Paused: the crawl is stopped but can resume while the run is still RUNNING.
  expect(readRunAnalysisCounts(run("RUNNING", {
    crawl_status: "stopped",
    available_actions: { resume_crawl: true },
    task_stats: stats
  }))).toEqual(unfinished);
  // Resumed: the run stays INTERRUPTED while the job crawls again.
  expect(readRunAnalysisCounts(run("INTERRUPTED", {
    crawl_status: "running",
    task_stats: stats
  }))).toEqual(unfinished);
  // Recoverable failure: login or rate limit, resume is offered.
  expect(readRunAnalysisCounts(run("FAILED", {
    crawl_status: "failed",
    available_actions: { resume_crawl: true },
    task_stats: stats
  }))).toEqual(unfinished);
  // Paused while no account is free: resume is hidden until an account frees
  // up, but collection itself can still continue, so the badge must not flip.
  expect(readRunAnalysisCounts(run("RUNNING", {
    crawl_status: "stopped",
    available_actions: { resume_crawl: false },
    task_stats: { ...stats, collection_resumable: true }
  }))).toEqual(unfinished);
  // A completed crawl that still offers resume has not really finished.
  expect(readRunAnalysisCounts(run("INTERRUPTED", {
    crawl_status: "completed",
    available_actions: { resume_crawl: true },
    task_stats: stats
  }))).toEqual(unfinished);
});

test("analysis progress on a cancelled run counts ingested posts but is never complete", () => {
  expect(readRunAnalysisCounts(run("FAILED", {
    crawl_status: "stopped",
    available_actions: { resume_crawl: false },
    task_stats: { planned_count: 7, ingested_count: 3, completed_analysis_count: 3 }
  }))).toEqual({ completedCount: 3, totalCount: 3, isComplete: false });
});

test("analysis progress shows the planned count before the job exists", () => {
  expect(readRunAnalysisCounts(run("QUEUED", {
    job_id: "",
    task_stats: { planned_count: 7 }
  }))).toEqual({ completedCount: 0, totalCount: 7, isComplete: false });
});

test("streamed audit results keep the planned denominator while collection runs", async () => {
  const result = await loadM3AnalysisRecords(run("RUNNING", {
    crawl_status: "running",
    task_stats: { planned_count: 7, ingested_count: 6, completed_analysis_count: 6 },
    audit_results: Array.from({ length: 6 }, (_, index) => ({
      audit_result_id: `audit-result-${index}`,
      content_key: `content-${index}`,
      platform: "dy",
      content_title: "内容",
      author_display_name: "作者",
      decision: "pass",
      risk_level: "none",
      summary: "",
      analyzed_at: "2026-09-01T08:00:00Z",
      evidence: []
    }))
  }));
  expect(result).toMatchObject({ completedCount: 6, totalCount: 7, isComplete: false });
});

test("run progress exposes only curated business counts and sanitizes provider failures", () => {
  const projection = run("FAILED", {
    error_code: "audit_provider_failed",
    error_message: "Provider returned invalid JSON at /internal/provider",
    task_stats: {
      ingested_count: 1,
      pending_analysis_count: 0,
      analyzing_count: 0,
      completed_analysis_count: 0,
      analysis_status_counts: { failed: 1 },
      batch_item_count: 8
    }
  });
  expect(buildRunProgressItems(projection)).toEqual([
    { label: "进入研判", value: 1 },
    { label: "待分析", value: 0 },
    { label: "分析中", value: 0 },
    { label: "已完成", value: 0 }
  ]);
  expect(formatRunFailureMessage(projection)).toBe("研判服务返回异常，本次调查已停止。");
});

test("empty crawl stays failed on workspace recovery and explains that no audit or report ran", () => {
  const projection = run("FAILED", {
    error_code: "no_valid_content_selected",
    error_message: "no_valid_content_selected: crawler returned no content"
  });
  expect(restoreInvestigationWorkspace(workspaceState({ run: projection })).status).toBe("调查失败");
  expect(formatRunFailureMessage(projection)).toContain("尚未进行审核或生成报告");
  expect(restoreInvestigationWorkspace(workspaceState({ run: run("INTERRUPTED") })).status).toBe("调查已中断");
});

for (const status of ["RUNNING", "AUDIT_COMPLETED", "INTERRUPTED"] as const) {
test(`${status} records come directly from the current Job projection`, async () => {
  let fetchCalls = 0;
  globalThis.fetch = async () => {
    fetchCalls += 1;
    throw new Error("AUDIT_COMPLETED must not fetch ReportVersion data");
  };
  const result = await loadM3AnalysisRecords(run(status, {
    crawl_status: "completed",
    analysis_status: "completed",
    task_stats: { ingested_count: 1, completed_analysis_count: 1 },
    report_status: "pending",
    audit_results: [{
      audit_result_id: "audit-result-1",
      content_key: "7590000000000000001",
      platform: "dy",
      content_title: "世界杯稳赚交流群",
      author_display_name: "内容作者甲",
      decision: "review",
      risk_level: "high",
      summary: "视频包含稳赚承诺和站外引流，建议复核。",
      analyzed_at: "2026-09-01T08:00:00Z",
      evidence: [{
        evidence_id: "ev-asr-1",
        evidence_type: "video_asr",
        content: "加入世界杯交流，宣称稳赚",
        translation: "",
        explanation: "命中稳赚承诺"
      }]
    }]
  }));

  expect(fetchCalls).toBe(0);
  expect(result).toMatchObject({ completedCount: 1, totalCount: 1, isComplete: true });
  expect(result.records[0]).toMatchObject({
    source: "m3-job",
    taskId: "job-1",
    outputId: "audit-result-1",
    platform: "抖音",
    author: "内容作者甲",
    decisionLabel: "需复核",
    riskLabel: "高风险",
    summary: "视频包含稳赚承诺和站外引流，建议复核。",
    evidenceCounts: { text: 0, ocr: 0, asr: 1, comment: 0, vision: 0 }
  });
});
}

test("published M3 records fail closed when the ReportVersion has no structured report", async () => {
  globalThis.fetch = async () => new Response(JSON.stringify({
    detail: "ReportVersion has no structured frontend report document"
  }), {
    status: 400,
    headers: { "Content-Type": "application/json" }
  });

  await expect(loadM3AnalysisRecords(run("PUBLISHED", {
    report_status: "published",
    report_version_id: "report-version-without-structured-report",
    task_stats: { ingested_count: 1, completed_analysis_count: 1 }
  }))).rejects.toThrow("ReportVersion has no structured frontend report document");
});

test("authoritative M3 progress is server-backed and reduced motion remains static", () => {
  const cardSource = readFileSync(
    new URL("../src/features/investigation/AgentCollaborationCard.tsx", import.meta.url),
    "utf8"
  );
  const recordsPageSource = readFileSync(
    new URL("../src/features/investigation/AnalysisRecordsPage.tsx", import.meta.url),
    "utf8"
  );
  const styles = readFileSync(
    new URL("../src/styles/investigation-workspace.css", import.meta.url),
    "utf8"
  );
  expect(cardSource).toContain("loadM3AnalysisRecords(run)");
  expect(cardSource).toContain("if (authoritative) return;");
  expect(cardSource).not.toContain("Object.entries(run.task_stats)");
  expect(recordsPageSource).toContain("getInvestigationWorkspaceState(investigationId)");
  expect(recordsPageSource).not.toContain("readStoredAnalysisRecords(investigationId)\n        || createCompletedAnalysisRecords()");
  expect(styles).toContain(".evidence-pipeline-svg.is-done *");
  expect(styles).toMatch(/@media \(prefers-reduced-motion: reduce\)[\s\S]*\.evidence-pipeline-svg \*/);
});

test("published report questions use the workspace/run handoff without report_session_id", async () => {
  const requestUrls: string[] = [];
  globalThis.fetch = async (input) => {
    requestUrls.push(String(input));
    return new Response(JSON.stringify({ turn_id: "turn-report-1", status: "running" }), {
      status: 202,
      headers: { "Content-Type": "application/json" }
    });
  };
  const accepted = await sendInvestigationWorkspaceReportTurn(
    "workspace-1",
    "run-1",
    { clientMessageId: "message-1", content: "报告中有哪些风险？" }
  );
  const resumed = await resumeInvestigationWorkspaceReportTurn(
    "workspace-1",
    "run-1",
    "turn-report-1"
  );
  expect(requestUrls).toEqual([
    "http://api.test/api/investigation-workspaces/workspace-1/runs/run-1/report-turns",
    "http://api.test/api/investigation-workspaces/workspace-1/runs/run-1/report-turns/turn-report-1/resume"
  ]);
  expect(JSON.stringify(accepted)).not.toContain("session_id");
  expect(JSON.stringify(resumed)).not.toContain("session_id");
});

test("published M3 report detail uses the Principal-scoped workspace/run route", async () => {
  let requestUrl = "";
  globalThis.fetch = async (input) => {
    requestUrl = String(input);
    return new Response(JSON.stringify({
      report_version_id: "report-version-1",
      report_id: "report-1",
      task_id: "run-1",
      version_number: 1,
      status: "published",
      title: "调查报告",
      published_at: "2026-08-28T00:00:00Z",
      presentation: {
        presentation_version: "human-report-v1",
        title: "调查报告",
        summary: { text: "摘要" },
        key_metrics: [],
        sections: [],
        case_blocks: [],
        conclusion: { text: "结论" },
        data_quality_note: { text: "说明" }
      }
    }), { status: 200, headers: { "Content-Type": "application/json" } });
  };

  const report = await getInvestigationWorkspacePublishedReport("workspace-1", "run-1");
  expect(report.report_version_id).toBe("report-version-1");
  expect(requestUrl).toBe(
    "http://api.test/api/investigation-workspaces/workspace-1/runs/run-1/published-report"
  );
  expect(requestUrl).not.toContain("report_session_id");
});

test("continuous workspace restores post-report resource turns after the report", () => {
  const state = workspaceState({
    resource_continuity_enabled: true,
    run: run("PUBLISHED", { report_status: "published", report_version_id: "published", created_at: "2026-08-28T00:01:00Z", updated_at: "2026-08-28T00:02:00Z" }),
    messages: [
      { message_id: "initial", turn_id: "t1", role: "user", content: "调查", sequence: 1, created_at: "2026-08-28T00:00:00Z" },
      { message_id: "edit-after-report", turn_id: "t2", role: "user", content: "修改规则", sequence: 2, created_at: "2026-08-28T00:04:00Z" }
    ],
    report_messages: [{ message_id: "old-report-answer", turn_id: "rt1", role: "assistant", content: "报告内容", sequence: 1, created_at: "2026-08-28T00:03:00Z" }]
  });
  const restored = restoreInvestigationWorkspace(state);
  expect(restored.creationBinding?.resourceContinuityEnabled).toBe(true);
  expect(restored.messages.map(m => m.id)).toEqual(["initial", "workspace-run:run-1", "msg-report-published", "old-report-answer", "edit-after-report"]);
});

for (const enabled of [false, true]) {
  test(`published workspace sends chat through ${enabled ? 'continuous' : 'report-only'} endpoint`, async ({ page }) => {
    const state = workspaceState({resource_continuity_enabled: enabled,
      run: run('PUBLISHED', {report_status:'published',report_version_id:'report-ui'})});
    const sent: string[] = [];
    await page.route('**/api/**', async route => {
      const req=route.request(); const path=decodeURIComponent(new URL(req.url()).pathname);
      if (req.method()==='POST') {
        sent.push(path);
        await route.fulfill({status:503,json:{detail:'验收仅检查入口路由'}}); return;
      }
      let data: unknown = {items:[],has_more:false};
      if (path==='/api/investigation-workspaces') data={items:[{...state.workspace,title:'连续会话验收',run_status:'PUBLISHED'}],has_more:false};
      else if (path.endsWith('/state')) data=state;
      // Report attachment validates ownership before enabling report-only chat.
      else if (path.endsWith('/published-report')) data={report_version_id:'report-ui',report_id:'report',task_id:state.run!.job_id,version_number:1,published_at:'2026-08-28T00:02:00Z',presentation:{title:'连续会话验收报告',key_metrics:[],sections:[],case_blocks:[]}};
      await route.fulfill({json:data});
    });
    await page.goto('/');
    await page.evaluate(async (sessionId) => {
      const load=(path: string)=>import(path);
      const {mountInvestigationWorkspace}=await load('/tests/presentationMount.tsx');
      const host=document.createElement('div');document.body.replaceChildren(host);
      await mountInvestigationWorkspace(host, sessionId);
    }, state.workspace.workspace_session_id);
    await expect(page.getByLabel('研判报告卡片').getByRole('heading', { name: '连续会话验收报告', exact: true })).toBeVisible();
    const input=page.locator('textarea');
    await input.fill('修改刚才的规则'); await input.press('Enter');
    await expect.poll(()=>sent.length).toBe(1);
    expect(sent[0]).toBe(enabled
      ? '/api/investigation-workspaces/investigation-session:workspace-1/turns'
      : '/api/investigation-workspaces/investigation-session:workspace-1/runs/run-1/report-turns');
  });
}

test("multi-round recovery keeps both runs, report targets and frozen draft cards in chronology", () => {
  const state = workspaceState();
  const firstArtifact = state.draft_artifact!;
  const secondArtifact = { ...firstArtifact, draft_id: "draft-2",
    draft: { ...firstArtifact.draft, id: "draft-2", title: "第二轮" },
    suggestion: { ...suggestion, title: "第二轮", search_terms: ["私拍"] },
    confirmation_preview: { ...preview, draft_id: "draft-2", resolved_search_terms: ["私拍"] } };
  const first = run("PUBLISHED", { job_id: "job-1", report_version_id: "report-1", created_at: "2026-08-28T00:02:00Z", completed_at: "2026-08-28T00:05:00Z" });
  const second = run("PUBLISHED", { run_id: "run-2", draft_id: "draft-2", job_id: "job-2", report_version_id: "report-2", created_at: "2026-08-28T00:06:00Z", completed_at: "2026-08-28T00:08:00Z" });
  state.rounds = [first, second].map((run, index) => ({ round_number: index + 1, label: `第${index + 1}次调查`, draft_id: run.draft_id, title: `第${index + 1}轮`, draft_revision: 3, draft_status: "QUEUED", run }));
  state.run = second;
  state.draft_artifact = secondArtifact;
  state.messages.push({ ...state.messages[1], message_id: "second-draft", created_at: "2026-08-28T00:03:00Z", artifact: secondArtifact });
  const restored = restoreInvestigationWorkspace(state);
  const pipelines = restored.messages.filter((message) => message.type === "agent_collaboration");
  const reports = restored.messages.filter((message) => message.type === "report_card");
  expect(pipelines.map((message) => message.runData?.run_id)).toEqual(["run-1", "run-2"]);
  expect(pipelines[0].draftData?.keywords).toEqual(suggestion.search_terms);
  expect(pipelines[1].draftData?.keywords).toEqual(["私拍"]);
  expect(restored.messages.find((message) => message.id === "message-assistant-1")?.draftData?.taskName).toBe(publicDraft.title);
  expect(reports.map((message) => message.reportTarget)).toEqual([
    { runId: "run-1", taskId: "job-1", reportVersionId: "report-1" },
    { runId: "run-2", taskId: "job-2", reportVersionId: "report-2" }
  ]);
  expect(restored.messages.map((message) => message.id)).toEqual([
    "message-user-1", "message-assistant-1", "workspace-run:run-1", "second-draft",
    "msg-report-report-1", "workspace-run:run-2", "msg-report-report-2"
  ]);
  expect(restoreInvestigationWorkspace(JSON.parse(JSON.stringify(state)))).toEqual(restored);
});

test("new round run updates preserve older cards and an unsubmitted later draft", async () => {
  const { applyWorkspaceRun } = await import("../src/features/investigation/workspaceRunMessages");
  const first = run("RUNNING");
  let session = restoreInvestigationWorkspace(workspaceState({ run: first }));
  const previous = session.messages.find((message) => message.runData?.run_id === first.run_id)!;
  session = { ...session, draft: { ...session.draft, taskName: "第二轮", keywords: ["私拍"], confirmed: false },
    creationBinding: { ...session.creationBinding!, draft: { ...publicDraft, id: "draft-2" }, run: undefined } };
  const afterFirst = applyWorkspaceRun(session, { ...first, status: "PUBLISHED", report_version_id: "report-1" });
  expect(afterFirst.draft).toEqual(session.draft);
  expect(afterFirst.creationBinding?.run).toBeUndefined();
  const second = run("QUEUED", { run_id: "run-2", draft_id: "draft-2" });
  const started = applyWorkspaceRun(afterFirst, second);
  expect(started.messages.filter((message) => message.type === "agent_collaboration")).toHaveLength(2);
  expect(started.messages.find((message) => message.runData?.run_id === "run-1")?.draftData).toEqual(previous.draftData);
  expect(started.messages.find((message) => message.runData?.run_id === "run-2")?.draftData?.keywords).toEqual(["私拍"]);
  expect(applyWorkspaceRun(started, second).messages).toEqual(started.messages);
});

const singlePostUrl = 'https://www.douyin.com/video/7713537910259250825';
function singlePostState(url = singlePostUrl) {
  const state = workspaceState();
  const artifact = state.draft_artifact!;
  artifact.draft.title = "指定视频风险调查";
  artifact.draft.objective = "调查指定视频及本次实收评论";
  artifact.draft.configuration.investigation = { mode: 'detail', post_url: url };
  artifact.confirmation_preview = { ...preview, title: artifact.draft.title, objective: artifact.draft.objective, mode: 'detail', post_url: url, platform: 'dy',
    resolved_search_terms: [], max_notes: 1, estimated_max_contents: 1,
    recall_plan: { ...preview.recall_plan, strategy: 'none' },
    blockers: [{ code: 'DETAIL_EXECUTION_UNAVAILABLE', message: 'internal diagnostic', resource_type: '', resource_id: '', latest_safe_summary: {} }], can_confirm: false };
  artifact.suggestion = { ...suggestion, title: artifact.draft.title, objective: artifact.draft.objective, mode: 'detail', post_url: url, search_terms: [], selected_platform: 'dy' };
  return state;
}

test('single-post recovery preserves the frozen target and hides keyword semantics across refresh', () => {
  const state = singlePostState();
  const recovered = restoreInvestigationWorkspace(JSON.parse(JSON.stringify(state)));
  expect(recovered.draft.mode).toBe('detail');
  expect(recovered.draft.postUrl).toBe(singlePostUrl);
  expect(recovered.draft.keywords).toEqual([]);
  expect(recovered.draft.taskType).toBe('单条视频调查');
  const view = buildConfirmationCardView(recovered.draft, recovered.creationBinding?.confirmationPreview);
  expect(view.termsOrCreator).toBe(singlePostUrl);
  expect(view.recallStrategy).toBe('仅调查指定作品');
  expect(view.canConfirm).toBe(false);
  expect(formatConfirmationBlockerMessage('DETAIL_EXECUTION_UNAVAILABLE', 'internal')).toContain('当前配置已保留');
});

test('single-post historical card keeps A when the active draft changes to B', () => {
  const state = singlePostState();
  const first = JSON.parse(JSON.stringify(state.draft_artifact!));
  const second = singlePostState('https://www.douyin.com/video/7713537910259250826').draft_artifact!;
  second.draft_id = second.draft.id = 'draft-second';
  second.confirmation_preview.draft_id = 'draft-second';
  state.messages = [{ ...state.messages[1], artifact: first }];
  state.draft_artifact = second;
  const restored = restoreInvestigationWorkspace(state);
  expect(restored.draft.postUrl).toBe(second.confirmation_preview.post_url);
  expect(restored.messages[0].draftData?.postUrl).toBe(singlePostUrl);
  expect(restored.messages[0].confirmationPreview?.post_url).toBe(singlePostUrl);
});

for (const width of [390, 1280]) {
  test(`single-post uses existing cards and truthful report evidence at ${width}px`, async ({ page }, testInfo) => {
    const state = singlePostState();
    const task = restoreInvestigationWorkspace(state).draft;
    const cardPreview = state.draft_artifact!.confirmation_preview;
    cardPreview.effective_parameters = { crawler_account_id: null, start_page: 1, max_notes: 1,
      max_total_notes: 1, max_comments: 3, max_concurrency: 1, max_items_per_minute: 5,
      collect_comments: true, get_sub_comment: false, collect_media: false, auto_analyze: true, analyze_limit: 1 };
    const report = { post_ref: 'A', title: '目标作品', source_url: singlePostUrl,
      investigation_evidence: { target_url: singlePostUrl, captured_at: '2026-12-03T00:00:00Z',
        interactions: { like_count: 0, comment_count: 100, collect_count: null, share_count: 2 },
        collected_comment_count: 3,
        collection_scope: { collect_comments: true, comment_limit: 3, get_sub_comment: false, collect_media: false },
        analysis_scope: { text_and_comments: true, video_audited: false, media_requested: false } } };
    await page.setViewportSize({ width, height: 1100 });
    await page.goto('/');
    await page.evaluate(async ({ task, cardPreview, report }) => {
      const load = (path: string) => import(path);
      const { mountSinglePostCards } = await load('/tests/presentationMount.tsx');
      const host = document.createElement('div'); document.body.replaceChildren(host);
      await mountSinglePostCards(host, task, cardPreview, report);
    }, { task, cardPreview, report });
    await expect(page.getByLabel('任务建议卡片')).toContainText(singlePostUrl);
    await expect(page.getByLabel('最终任务确认卡')).toContainText('仅采集指定的 1 条作品');
    await expect(page.getByRole('button', { name: '确认并开始调查' })).toBeDisabled();
    await expect(page.getByRole('button', { name: '编辑主题与变体' })).toHaveCount(0);
    await expect(page.getByLabel('任务配置轻量摘要')).toContainText(singlePostUrl);
    for (const label of ['任务建议卡片', '最终任务确认卡', '任务配置轻量摘要']) {
      const target = page.getByLabel(label).getByRole('link', { name: singlePostUrl, exact: true });
      await expect(target).toHaveAttribute('href', singlePostUrl);
      await expect(target).toHaveAttribute('target', '_blank');
      await expect(target).toHaveAttribute('rel', 'noopener noreferrer');
    }
    await expect(page.getByLabel('本次审核范围')).toContainText('不采集、不审核');
    await expect(page.getByLabel('本次调查证据范围')).toContainText('点赞 0 · 收藏 未知');
    await expect(page.getByLabel('本次调查证据范围')).toContainText('本次实收评论：3 条');
    await expect(page.getByLabel('本次调查证据范围')).toContainText('未取得视频画面与声音审核结果');
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await page.screenshot({ path: testInfo.outputPath(`frontend-${width}.png`), fullPage: true });
  });
}

test('single-post parameters show effective values read-only without changing global settings', async ({ page }) => {
  const preview = singlePostState().draft_artifact!.confirmation_preview;
  preview.effective_parameters = { crawler_account_id: null, start_page: 1, max_notes: 1, max_total_notes: 1, max_comments: 3, max_concurrency: 1, max_items_per_minute: 5, collect_comments: true, get_sub_comment: false, collect_media: false, auto_analyze: true, analyze_limit: 1 };
  preview.requested_parameters = { ...preview.effective_parameters, max_total_notes: 5, max_comments: 10, collect_media: true };
  await page.route('**/api/crawler-accounts**', route => route.fulfill({ json: { items: [] } }));
  await page.goto('/');
  await page.evaluate(async preview => {
    const load = (path: string) => import(path);
    const { mountSinglePostParameters } = await load('/tests/presentationMount.tsx');
    const host = document.createElement('div'); document.body.replaceChildren(host);
    await mountSinglePostParameters(host, preview);
  }, preview);
  await expect(page.getByLabel('单任务总采集上限', { exact: true })).toHaveValue('1');
  await expect(page.getByLabel('每帖一级评论上限', { exact: true })).toHaveValue('3');
  await expect(page.getByLabel('采集并审核图片与视频', { exact: true })).not.toBeChecked();
  await expect(page.getByLabel('每帖一级评论上限', { exact: true })).toBeDisabled();
  await expect(page.getByRole('button', { name: '保存采集与分析参数' })).toHaveCount(0);
  await expect(page.getByLabel('起始页', { exact: true })).toHaveCount(0);
  await expect(page.getByLabel('采集与分析参数', { exact: true })).not.toContainText('关键词');
});

test('requesting media does not imply video audit success in report evidence', async ({ page }) => {
  const state = singlePostState();
  const task = restoreInvestigationWorkspace(state).draft;
  const cardPreview = state.draft_artifact!.confirmation_preview;
  const report = { post_ref: 'A', title: '目标作品', source_url: singlePostUrl,
    investigation_evidence: { target_url: singlePostUrl, captured_at: '2026-12-03T00:00:00Z',
      interactions: { like_count: 0, comment_count: 1, collect_count: 0, share_count: 0 },
      collected_comment_count: 1,
      collection_scope: { collect_comments: true, comment_limit: 1, get_sub_comment: false, collect_media: true },
      analysis_scope: { text_and_comments: true, video_audited: false, media_requested: true } } };
  for (const audited of [false, true]) {
    report.investigation_evidence.analysis_scope.video_audited = audited;
    await page.goto('/');
    await page.evaluate(async ({ task, cardPreview, report }) => {
      const load = (path: string) => import(path);
      const { mountSinglePostCards } = await load('/tests/presentationMount.tsx');
      const host = document.createElement('div'); document.body.replaceChildren(host);
      await mountSinglePostCards(host, task, cardPreview, report);
    }, { task, cardPreview, report });
    await expect(page.getByLabel('本次调查证据范围')).toContainText(audited
      ? '本次已完成视频画面与声音审核' : '本次未取得视频画面与声音审核结果');
  }
});
