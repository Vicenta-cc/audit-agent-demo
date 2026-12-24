import { commentProfileUrl } from "../../services/focusUsers";
import { ProfileInvestigationButton } from "../investigation/ProfileInvestigationButton";
import type { OpenProfileInvestigation } from "../../services/investigationCreation";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { fetchReportAuditDetail } from "../../services/reports";
import { useLocation, useNavigate, useParams, useOutletContext } from "react-router-dom";
import { getReturnNavigationState } from "../../app/listNavigation";
import {
  ArrowLeft,
  CheckCircle2,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  CircleAlert,
  Clock3,
  ExternalLink,
  FileText,
  Image as ImageIcon,
  Link2,
  MessageSquare,
  Mic,
  MoreHorizontal,
  Play,
  Search,
  ScanEye,
  ShieldAlert,
  ShieldCheck,
  UserPlus,
  UserRound,
  X
} from "lucide-react";
import { Button } from "../../components/common/Button";
import { DropdownMenu } from "../../components/common/DropdownMenu";
import { IconButton } from "../../components/common/IconButton";
import { ErrorState } from "../../components/feedback/ErrorState";
import { LoadingState } from "../../components/feedback/LoadingState";
import { FocusUserDialog, FocusUserNotice, type FocusUserDraft, type SavedFocusUser } from "../focus-users/FocusUserDialog";
import { Toast } from "../../components/feedback/Toast";
import {
  fetchAuditResultDetail,
  fetchAuditResults,
  fetchJob,
  getPlatformLabel,
  mapJobsToMonitorTasks
} from "../../services/jobs";
import type {
  AuditComment,
  AuditEvidenceGroup,
  AuditEvidenceGroupItem,
  AuditResult,
  AuditResultDetail,
  MonitorTask,
  RawJob
} from "../../types/jobs";
import type { RiskLevel, TaskOutputItem } from "../../types/taskOutputs";
import { formatDetailDateTime, getOutputKey, isNoRiskOutput, mapAuditResultToTaskOutput } from "./taskOutputUtils";
import { evidenceSeconds, formatEvidenceTime, formatEvidenceRange, formatFramePosition, frameTimeRange } from "./evidenceTime";

import { buildOcrText } from "./recognitionText";

type EvidenceType = "text" | "ocr" | "asr" | "comment" | "vision";

interface MediaItem {
  id: string;
  type: "image" | "video";
  label: string;
  url: string;
  caption: string;
}

interface DetailComment {
  id: string;
  name: string;
  avatarUrl: string;
  region: string;
  content: string;
  time: string;
  profileUrl: string;
  rawIdentity: string;
  translation: string;
  pictures: string[];
  auditStatus: string;
  riskScore: number | null;
  riskLevel: string;
  raw: AuditComment;
}

interface DetailTranscript {
  source: string;
  translation: string;
}

const evidenceTabs: Array<{
  type: EvidenceType;
  label: string;
  shortLabel: string;
  Icon: typeof FileText;
}> = [
  { type: "text", label: "文本证据", shortLabel: "文本", Icon: FileText },
  { type: "ocr", label: "画面文字", shortLabel: "OCR", Icon: ImageIcon },
  { type: "asr", label: "音频证据", shortLabel: "ASR", Icon: Mic },
  { type: "comment", label: "评论证据", shortLabel: "评论", Icon: MessageSquare },
  { type: "vision", label: "视觉证据", shortLabel: "视觉", Icon: ScanEye }
];

const INITIAL_COMMENT_RENDER_COUNT = 20;

export function TaskOutputDetailPage() {
  const { taskId = "", outputId = "" } = useParams();
  const navigate = useNavigate();
  const { openProfileInvestigation } = useOutletContext<{ openProfileInvestigation: OpenProfileInvestigation }>();
  const location = useLocation();
  const returnNavigation = getReturnNavigationState(location.state);
  const reportVersion = new URLSearchParams(location.search).get("report_version") || "";
  const postRef = new URLSearchParams(location.search).get("post_ref") || "";
  const commentsRef = useRef<HTMLDivElement>(null);
  const evidenceListRef = useRef<HTMLDivElement>(null);
  const videoRef = useRef<HTMLVideoElement>(null);
  const [detail, setDetail] = useState<AuditResultDetail | null>(null);
  const [task, setTask] = useState<MonitorTask | null>(null);
  const [job, setJob] = useState<RawJob | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [mediaIndex, setMediaIndex] = useState(0);
  const [activeEvidenceType, setActiveEvidenceType] = useState<EvidenceType>("text");
  const [contentDialog, setContentDialog] = useState<"body" | "asr" | "ocr" | null>(null);
  const contentTriggerRef = useRef<HTMLButtonElement | null>(null);
  const closeContentDialog = useCallback(() => {
    setContentDialog(null);
    contentTriggerRef.current?.focus();
  }, []);
  const openContentDialog = (kind: "body" | "asr" | "ocr", trigger: HTMLButtonElement) => {
    contentTriggerRef.current = trigger;
    setContentDialog(kind);
  };
  const [commentsDrawerOpen, setCommentsDrawerOpen] = useState(false);
  const [linkDraft, setLinkDraft] = useState<FocusUserDraft | null>(null);
  const [savedLink, setSavedLink] = useState<SavedFocusUser | null>(null);
  useEffect(() => { setLinkDraft(null); setSavedLink(null); }, [taskId, outputId, reportVersion, postRef]);
  const [moreOpen, setMoreOpen] = useState(false);
  const [pendingSeek, setPendingSeek] = useState<number | null>(null);
  const [toast, setToast] = useState<{ message: string; tone?: "success" | "info" } | null>(null);

  const loadData = useCallback(async () => {
    if (!outputId) {
      setError("缺少内容结果 ID");
      setLoading(false);
      return;
    }

    setLoading(true);
    setError("");
    try {
      if (Boolean(reportVersion) !== Boolean(postRef)) throw new Error("报告审核记录引用不完整");
      const routeJobPromise = taskId ? fetchJob(taskId).catch(() => null) : Promise.resolve(null);
      const [nextDetail, routeJob] = await Promise.all([reportVersion && postRef ? fetchReportAuditDetail(reportVersion, postRef) : loadOutputDetail(taskId, outputId), routeJobPromise]);
      const resultJobId = String(nextDetail.audit_result.job_id || taskId || "");
      if (reportVersion && (resultJobId !== taskId || String(nextDetail.audit_result.audit_result_id) !== outputId)) {
        throw new Error("报告记录与当前审核页面不匹配");
      }
      const matchedJob = routeJob?.id === resultJobId
        ? routeJob
        : resultJobId
          ? await fetchJob(resultJobId).catch(() => null)
          : null;
      setDetail(nextDetail);
      setJob(matchedJob);
      setTask(matchedJob ? mapJobsToMonitorTasks([matchedJob], [nextDetail.audit_result])[0] || null : null);
    } catch (err) {
      setError(err instanceof Error ? err.message : "加载风险内容详情失败");
    } finally {
      setLoading(false);
    }
  }, [outputId, taskId, reportVersion, postRef]);

  useEffect(() => {
    void loadData();
  }, [loadData]);

  useEffect(() => {
    if (!toast) return;
    const timer = window.setTimeout(() => setToast(null), 2200);
    return () => window.clearTimeout(timer);
  }, [toast]);

  useEffect(() => {
    if (detail && location.hash === "#comments") {
      document.getElementById("comments")?.scrollIntoView({ block: "center" });
    }
  }, [detail, location.hash]);

  const item = useMemo(() => (detail ? mapAuditResultToTaskOutput(detail.audit_result) : null), [detail]);
  const groups = useMemo(() => normalizeEvidenceGroups(detail), [detail]);
  const groupsByType = useMemo(() => new Map(groups.map((group) => [group.type as EvidenceType, group])), [groups]);
  const mediaItems = useMemo(() => (detail && item ? collectOriginalMedia(detail.audit_result, item) : []), [detail, item]);
  const originalText = useMemo(() => (detail ? buildOriginalText(detail.audit_result) : ""), [detail]);
  const translatedText = useMemo(() => (detail ? buildTranslatedText(detail.audit_result) : ""), [detail]);
  const transcript = useMemo(() => (detail ? buildTranscript(detail.audit_result) : { source: "", translation: "" }), [detail]);
  const ocrText = useMemo(() => buildOcrText(detail?.audit_result || {}), [detail]);
  const comments = useMemo(() => (detail ? normalizeComments(detail.audit_result.comments || [], String(detail.audit_result.job_id || "")) : []), [detail]);
  const visibleComments = comments.slice(0, INITIAL_COMMENT_RENDER_COUNT);
  const currentMedia = mediaItems.length ? mediaItems[Math.min(mediaIndex, mediaItems.length - 1)] : null;

  useEffect(() => {
    const firstAvailable = evidenceTabs.find((tab) => (groupsByType.get(tab.type)?.count || 0) > 0)?.type || "text";
    setActiveEvidenceType((current) => {
      const currentCount = groupsByType.get(current)?.count || 0;
      return currentCount > 0 ? current : firstAvailable;
    });
  }, [groupsByType]);

  useEffect(() => {
    setMediaIndex(0);
    setContentDialog(null);
    setCommentsDrawerOpen(false);
  }, [outputId]);

  useEffect(() => {
    evidenceListRef.current?.scrollTo({ left: 0 });
  }, [activeEvidenceType]);

  useEffect(() => {
    if (!contentDialog) return;
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === "Escape") closeContentDialog();
    };
    window.addEventListener("keydown", closeOnEscape);
    return () => window.removeEventListener("keydown", closeOnEscape);
  }, [contentDialog, closeContentDialog]);

  useEffect(() => {
    if (pendingSeek === null || !videoRef.current || currentMedia?.type !== "video") return;
    const video = videoRef.current;
    const seek = () => {
      video.currentTime = pendingSeek;
      void video.play().catch(() => undefined);
      setPendingSeek(null);
    };
    if (video.readyState >= 1) seek();
    else video.addEventListener("loadedmetadata", seek, { once: true });
    return () => video.removeEventListener("loadedmetadata", seek);
  }, [currentMedia?.type, mediaIndex, pendingSeek]);

  if (loading && !detail) {
    return <main className="task-output-detail-page"><LoadingState label="正在加载风险内容询证详情..." /></main>;
  }

  if (error || !detail || !item) {
    return (
      <main className="task-output-detail-page">
        <ErrorState message={error || "未找到风险内容详情"} onRetry={() => void loadData()} />
      </main>
    );
  }

  const result = detail.audit_result;
  const auditGaps = result.audit_gaps || [];
  const activeGroup = groupsByType.get(activeEvidenceType) || emptyGroup(activeEvidenceType);
  const publishedAt = getPublishedAt(result);
  const batchLabel = firstText(stringField(result, "batch_id"), stringField(result, "batch"), result.job_id, "--");
  const commentTotal = Number(result.comments_count || result.comment_count || result.comments?.length || 0);
  const unreviewedComments = comments.filter(comment => comment.auditStatus !== "completed").length;
  const reviewedComments = comments.length - unreviewedComments;
  const rawVerdictSummary = firstText(item.summary, result.desc, result.title, "暂无内容摘要");
  // The saved summary retains coverage for reports; this page presents it in a dedicated notice.
  const verdictSummary = unreviewedComments > 0
    ? rawVerdictSummary.replace(/^部分完成：评论 \d+\/\d+ 条已审核，\d+ 条未完成、需人工复核；结论仅覆盖已审核内容。/, "") || "暂无已审核内容的结论摘要"
    : rawVerdictSummary;
  const fallbackReturnTo = task ? `/tasks/${encodeURIComponent(task.id)}/outputs` : "/risk";
  const returnLabel = returnNavigation?.returnLabel || (task ? "监控任务" : "风险研判");
  const returnTitle = returnNavigation?.returnTitle || (task?.name || "风险研判工作台");

  const handleReturn = () => {
    if (returnNavigation) navigate(-1);
    else navigate(fallbackReturnTo);
  };

  const goMedia = (direction: -1 | 1) => {
    if (mediaItems.length < 2) return;
    setMediaIndex((current) => (current + direction + mediaItems.length) % mediaItems.length);
  };

  const copyOutputNumber = async () => {
    await navigator.clipboard?.writeText(item.number);
    setToast({ message: "已复制结果编号", tone: "success" });
    setMoreOpen(false);
  };

  const copySourceUrl = async () => {
    if (!item.sourceUrl) {
      setToast({ message: "当前内容没有来源链接", tone: "info" });
      setMoreOpen(false);
      return;
    }
    await navigator.clipboard?.writeText(item.sourceUrl);
    setToast({ message: "已复制来源链接", tone: "success" });
    setMoreOpen(false);
  };

  const handleLinkComment = async (comment: DetailComment) => {
    if (loading || reportVersion || postRef || detail.report_snapshot) {
      setToast({ message: "历史报告中的账号可在报告问答中继续查询", tone: "info" });
      return;
    }
    setSavedLink(null);
    setLinkDraft({ kind: "comment", context: buildCommentRelationContext(result, comment), accountName: item.author, commentName: comment.name });
  };

  const handleAnalyzeCommentUser = async (comment: DetailComment) => {
    if (loading) throw new Error("详情正在加载，请稍后重试。");
    await openProfileInvestigation({ name: comment.name, platform: result.platform || "", profileUrl: comment.profileUrl });
  };

  const scrollComments = (direction: -1 | 1) => {
    const container = commentsRef.current;
    if (!container) return;
    container.scrollBy({ left: direction * Math.max(320, container.clientWidth * 0.78), behavior: "smooth" });
  };

  const scrollEvidence = (direction: -1 | 1) => {
    const container = evidenceListRef.current;
    if (!container) return;
    const items = Array.from(container.querySelectorAll<HTMLElement>(".detail-evidence-item"));
    if (!items.length) return;
    const paddingLeft = Number.parseFloat(window.getComputedStyle(container).paddingLeft) || 0;
    const containerLeft = container.getBoundingClientRect().left;
    const targets = items.map((item) => (
      item.getBoundingClientRect().left - containerLeft + container.scrollLeft - paddingLeft
    ));
    const currentIndex = targets.reduce((closest, target, index) => (
      Math.abs(target - container.scrollLeft) < Math.abs(targets[closest] - container.scrollLeft) ? index : closest
    ), 0);
    const nextIndex = Math.min(items.length - 1, Math.max(0, currentIndex + direction));
    container.scrollTo({ left: targets[nextIndex], behavior: "smooth" });
  };

  const playEvidenceAt = (seconds: number) => {
    const videoIndex = mediaItems.findIndex((media) => media.type === "video");
    if (videoIndex < 0) {
      setToast({ message: "当前内容没有可播放的视频", tone: "info" });
      return;
    }
    setMediaIndex(videoIndex);
    setPendingSeek(Math.max(0, seconds));
  };

  return (
    <main className="task-output-detail-page">
      <section className="detail-summary-shell" aria-label="内容摘要">
        <div className="detail-breadcrumb">
          <button type="button" onClick={handleReturn}>
            <ArrowLeft size={16} />
            <span>{returnLabel}</span>
          </button>
          <span>/</span>
          <button type="button" onClick={handleReturn}>{returnTitle}</button>
          <span>/ 内容详情</span>
        </div>

        <div className="detail-summary-main">
          <div className="detail-title-area">
            <h1 title={item.title}>{item.title}</h1>
            <div className="detail-compact-meta">
              <span className="detail-platform-tag">{getPlatformLabel(result.platform, job?.input_type)}</span>
              <span>作者：{item.author}</span>
              {!loading && !reportVersion && !postRef && !detail.report_snapshot && <Button type="button" size="small" onClick={() => {
                setSavedLink(null);
                setLinkDraft({ kind: "publisher", accountName: item.author,
                  context: { source_job_id: String(result.job_id || taskId), audit_result_id: Number(result.audit_result_id || result.id) } });
              }}><UserPlus size={15} />加入重点用户</Button>}
              <span>发布时间：{publishedAt}</span>
            </div>
          </div>

          <div className="detail-top-actions">
            {item.sourceUrl ? (
              <a className="detail-source-link" href={item.sourceUrl} target="_blank" rel="noreferrer">
                查看来源
                <ExternalLink size={15} />
              </a>
            ) : null}
            <DropdownMenu
              open={moreOpen}
              onClose={() => setMoreOpen(false)}
              trigger={(
                <Button type="button" variant="secondary" onClick={() => setMoreOpen((current) => !current)}>
                  更多操作
                  <MoreHorizontal size={16} />
                </Button>
              )}
            >
              <button type="button" onClick={() => void copySourceUrl()}>复制来源链接</button>
              <button type="button" onClick={() => void copyOutputNumber()}>复制结果编号</button>
              <button type="button" onClick={handleReturn}>返回{returnTitle}</button>
            </DropdownMenu>
          </div>
        </div>
      </section>

      {auditGaps.length > 0 || unreviewedComments > 0 ? (
        <details className="detail-audit-notice" key={outputId}>
          <summary className="detail-audit-notice-summary">
            <span className="detail-audit-notice-icon"><CircleAlert size={18} aria-hidden="true" /></span>
            <span className="detail-audit-notice-title">待人工复核</span>
            <span className="detail-audit-notice-counts">
              {auditGaps.length > 0 ? <span>审核环节 <b>{auditGaps.length}</b> 项未完成</span> : null}
              {unreviewedComments > 0 ? <span>评论 <b>{unreviewedComments}</b> 条未审核</span> : null}
            </span>
            <span className="detail-audit-notice-toggle">
              <span className="detail-audit-notice-expand">查看详情</span>
              <span className="detail-audit-notice-collapse">收起详情</span>
              <ChevronDown size={16} aria-hidden="true" />
            </span>
          </summary>
          <div className="detail-audit-notice-content">
            <p>{auditGaps.length > 0 ? "以下环节被模型供应商内容安全检查拦截，已跳过并保留记录。" : "未审核评论已保留。"}未完成部分不代表违规，也不计入无风险结论。</p>
            <ul className="detail-audit-notice-items">
              {auditGaps.map((gap, index) => {
                const start = evidenceSeconds(gap.start);
                const isVideo = gap.source?.startsWith("video:");
                return (
                  <li key={`${gap.stage}-${gap.source}-${index}`}>
                    <div className="detail-audit-notice-item-label">
                      <span>{gap.label}</span>
                      {gap.risk_library_label ? <small>{gap.risk_library_label}</small> : null}
                    </div>
                    {isVideo ? <span className="detail-audit-notice-time">{start === null ? "时间范围未提供" : formatEvidenceRange(start, gap.end ?? start)}</span> : null}
                    {isVideo && start !== null && mediaItems.some(media => media.type === "video") ? (
                      <button type="button" className="detail-audit-notice-action" onClick={() => playEvidenceAt(start)} aria-label={`定位 ${formatEvidenceTime(start)} 人工复核`}>
                        <Play size={14} aria-hidden="true" />定位视频
                      </button>
                    ) : null}
                  </li>
                );
              })}
              {unreviewedComments > 0 ? (
                <li>
                  <div className="detail-audit-notice-item-label"><span>评论审核</span><small>已采集 {commentTotal} 条{commentTotal !== comments.length ? ` · 可展示 ${comments.length} 条` : ""} · 已审核 {reviewedComments} 条 · 未审核 {unreviewedComments} 条</small></div>
                  <button type="button" className="detail-audit-notice-action" onClick={() => commentsRef.current?.scrollIntoView({ behavior: "smooth", block: "center" })}>查看评论<ChevronRight size={14} aria-hidden="true" /></button>
                </li>
              ) : null}
            </ul>
            <p>结论仅覆盖已审核内容；整帖汇总未完成时，阶段证据仍需人工结合语境复核。</p>
          </div>
        </details>
      ) : null}

      <section className="detail-main-grid" aria-label="原始内容与研判证据">
        <article className="detail-card original-card">
          <header className="detail-card-header">
            <h2>原始内容</h2>
            {mediaItems.length > 1 ? <span>{mediaIndex + 1} / {mediaItems.length}</span> : null}
          </header>

          <div className="detail-media-stage">
            {currentMedia ? (
              currentMedia.type === "video" ? (
                <video ref={videoRef} controls preload="metadata" playsInline src={currentMedia.url} />
              ) : (
                <img src={currentMedia.url} alt={currentMedia.label} />
              )
            ) : (
              <div className="detail-media-empty">
                <ImageIcon size={38} />
                <strong>{result.report_snapshot_source ? "当前报告未保存可回放的视频或图片" : "暂无可展示的原始素材"}</strong>
                {result.report_snapshot_source ? <span>帖子正文、语音转写和审核结论仍可继续查看。</span> : null}
              </div>
            )}

            {mediaItems.length > 1 ? (
              <>
                <IconButton className="detail-media-arrow detail-media-prev" type="button" aria-label="上一张" onClick={() => goMedia(-1)}>
                  <ChevronLeft size={20} />
                </IconButton>
                <IconButton className="detail-media-arrow detail-media-next" type="button" aria-label="下一张" onClick={() => goMedia(1)}>
                  <ChevronRight size={20} />
                </IconButton>
                <div className="detail-media-pagination">
                  <span>{mediaIndex + 1} / {mediaItems.length}</span>
                  <div>
                    {mediaItems.map((media, index) => (
                      <button
                        key={media.id}
                        className={index === mediaIndex ? "is-active" : ""}
                        type="button"
                        aria-label={`切换到${media.label}`}
                        onClick={() => setMediaIndex(index)}
                      />
                    ))}
                  </div>
                </div>
              </>
            ) : null}
          </div>

          <div className="detail-content-previews">
            <button className="detail-content-preview" type="button" aria-haspopup="dialog" onClick={(event) => openContentDialog("body", event.currentTarget)}>
              <span className="detail-content-preview-head">
                <strong>正文</strong>
                <ChevronRight size={15} />
              </span>
              <span className={`detail-content-preview-copy${originalText ? "" : " is-empty"}`}>
                {originalText || "暂无原文正文"}
              </span>
              {translatedText ? (
                <span className="detail-content-preview-translation">
                  <strong>中文译文</strong>
                  <span>{translatedText}</span>
                </span>
              ) : null}
            </button>

            <div className={`detail-recognition-previews${transcript.source || transcript.translation ? "" : " is-single"}`}>
              {transcript.source || transcript.translation ? (
                <button className="detail-content-preview detail-transcript-preview" type="button" aria-haspopup="dialog" onClick={(event) => openContentDialog("asr", event.currentTarget)}>
                  <span className="detail-content-preview-head">
                    <strong>音视频 ASR</strong>
                    <ChevronRight size={15} />
                  </span>
                  {transcript.source ? <span className="detail-content-preview-copy">{transcript.source}</span> : null}
                  {transcript.translation ? (
                    <span className="detail-content-preview-translation">
                      <strong>中文译文</strong>
                      <span>{transcript.translation}</span>
                    </span>
                  ) : null}
                </button>
              ) : null}
              <button className="detail-content-preview detail-ocr-preview" type="button" aria-haspopup="dialog" onClick={(event) => openContentDialog("ocr", event.currentTarget)}>
                <span className="detail-content-preview-head"><strong>画面 OCR</strong><ChevronRight size={15} /></span>
                <span className="detail-content-preview-copy">{ocrText.preview}</span>
              </button>
            </div>
          </div>
        </article>



        <article className="detail-card judgement-card">
          <header className="detail-card-header">
            <h2>研判结论与风险证据</h2>
            {detail.is_historical_config ? <span className="detail-history-note">历史配置</span> : null}
          </header>

          <section className={`detail-verdict detail-verdict-${riskTone(item.riskLevel)}`} aria-label="研判结论">
            <div className="detail-verdict-status">
              <div className="detail-verdict-icon">{riskIcon(item.riskLevel)}</div>
              <strong>{item.riskLevel}</strong>
            </div>
            <p className="detail-verdict-summary">{verdictSummary}</p>
          </section>

          <div className="detail-evidence-tabs" role="tablist" aria-label="证据类型">
            {evidenceTabs.map(({ type, label, Icon }) => {
              const count = groupsByType.get(type)?.count || 0;
              return (
                <button
                  key={type}
                  className={activeEvidenceType === type ? "is-active" : ""}
                  type="button"
                  role="tab"
                  aria-selected={activeEvidenceType === type}
                  onClick={() => setActiveEvidenceType(type)}
                >
                  <Icon size={17} />
                  <span>{label}</span>
                  <strong>{count}</strong>
                </button>
              );
            })}
          </div>

          <section className="detail-evidence-panel" aria-label={`${activeGroup.label}详情`}>
            <div className="detail-evidence-panel-head">
              <div>
                <strong>{activeGroup.label || evidenceLabel(activeEvidenceType)}</strong>
                <span>{activeGroup.count || 0} 条命中</span>
              </div>
              <div className="detail-evidence-panel-controls">
                <span>{activeGroup.confidence || "待确认"}</span>
                {activeEvidenceType === "comment" && (activeGroup.items?.length || 0) > 1 ? (
                  <span className="detail-evidence-pager">
                    <IconButton type="button" aria-label="上一条评论证据" onClick={() => scrollEvidence(-1)}>
                      <ChevronLeft size={16} />
                    </IconButton>
                    <IconButton type="button" aria-label="下一条评论证据" onClick={() => scrollEvidence(1)}>
                      <ChevronRight size={16} />
                    </IconButton>
                  </span>
                ) : null}
              </div>
            </div>

            {activeGroup.items?.length ? (
              <div ref={evidenceListRef} className={`detail-evidence-list${activeEvidenceType === "comment" ? " is-horizontal" : ""}`}>
                {activeGroup.items.map((evidence, index) => (
                  <EvidenceDetail
                    key={evidence.id || `${activeEvidenceType}-${index}`}
                    evidence={evidence}
                    group={activeGroup}
                    index={index}
                    jobId={String(result.job_id || "")}
                    comment={resolveEvidenceComment(evidence, comments)}
                    onLinkComment={handleLinkComment}
                    onAnalyzeCommentUser={handleAnalyzeCommentUser}
                    onPlayAt={playEvidenceAt}
                    hasVideo={mediaItems.some((media) => media.type === "video")}
                  />
                ))}
              </div>
            ) : (
              <div className="detail-evidence-empty">
                <CheckCircle2 size={24} />
                <span>暂无{evidenceLabel(activeEvidenceType)}命中</span>
              </div>
            )}
          </section>

          <footer className="detail-meta-bar">
            <span>来源任务 <strong>{task?.name || job?.display_name || result.job_id || "--"}</strong></span>
            <span>抓取批次 <strong>{batchLabel}</strong></span>
            <span>发布时间 <strong>{publishedAt}</strong></span>
          </footer>
        </article>
      </section>

      {contentDialog ? (
        <div className="detail-transcript-backdrop" role="presentation" onMouseDown={(event) => {
          if (event.currentTarget === event.target) closeContentDialog();
        }}>
          <section className="detail-transcript-dialog" role="dialog" aria-modal="true" aria-labelledby="detail-transcript-title">
            <header>
              <div>
                <span>原始内容</span>
                <h2 id="detail-transcript-title">{contentDialog === "ocr" ? "画面 OCR 原文" : contentDialog === "asr" ? "音视频 ASR 原文" : "正文原文"}</h2>
              </div>
              <IconButton type="button" aria-label="关闭文字详情" onClick={closeContentDialog} autoFocus>
                <X size={19} />
              </IconButton>
            </header>
            <div className="detail-transcript-body is-single-column">
              {contentDialog === "body" && originalText ? (
                <section>
                  <h3>正文原文</h3>
                  <p dir="auto">{originalText}</p>
                </section>
              ) : null}
              {contentDialog === "body" && translatedText ? (
                <section>
                  <h3>正文中文译文</h3>
                  <p dir="auto">{translatedText}</p>
                </section>
              ) : null}
              {contentDialog === "asr" && transcript.source ? (
                <section>
                  <h3>音视频 ASR 原文</h3>
                  <p dir="auto">{transcript.source}</p>
                </section>
              ) : null}
              {contentDialog === "asr" && transcript.translation ? (
                <section>
                  <h3>音视频 ASR 中文译文</h3>
                  <p dir="auto">{transcript.translation}</p>
                </section>
              ) : null}
              {contentDialog === "body" && !originalText && !translatedText ? <div className="detail-transcript-empty">暂无原文正文</div> : null}
              {contentDialog === "asr" && !transcript.source && !transcript.translation ? <div className="detail-transcript-empty">暂无音视频转写文字</div> : null}
              {contentDialog === "ocr" ? ocrText.entries.length ? (
                <dl className="detail-ocr-text-list">
                  {ocrText.entries.map(entry => <div className="detail-ocr-text-row" key={entry.id}>
                    <dt>{entry.label}</dt>
                    <dd>
                      {entry.source ? <p dir="auto">{entry.source}</p> : null}
                      {entry.translation ? <div className="detail-ocr-translation"><h3>中文译文</h3><p dir="auto">{entry.translation}</p></div> : null}
                      {entry.message ? <p className="detail-ocr-text-status">{entry.message}</p> : null}
                    </dd>
                  </div>)}
                </dl>
              ) : <div className="detail-transcript-empty">{ocrText.emptyMessage}</div> : null}
            </div>
          </section>
        </div>
      ) : null}

      <section id="comments" className="detail-comments-section" aria-label="逐条评论审核">
        <header className="detail-comments-header">
          <div>
            <h2>逐条评论审核</h2>
            <span>已采集 {commentTotal.toLocaleString("zh-CN")} 条{commentTotal !== comments.length ? ` · 展示 ${comments.length.toLocaleString("zh-CN")} 条` : ""}</span>
          </div>
          {comments.length > INITIAL_COMMENT_RENDER_COUNT ? (
            <button type="button" aria-haspopup="dialog" onClick={() => setCommentsDrawerOpen(true)}>
              查看全部 {comments.length.toLocaleString("zh-CN")} 条
              <ChevronRight size={15} />
            </button>
          ) : null}
        </header>

        <div className="detail-comments-carousel">
          <IconButton type="button" className="detail-comment-arrow prev" aria-label="向左查看评论" onClick={() => scrollComments(-1)} disabled={!comments.length}>
            <ChevronLeft size={19} />
          </IconButton>
          <div className="detail-comment-track" ref={commentsRef}>
            {visibleComments.length ? visibleComments.map((comment) => (
              <article className="detail-comment-card" key={comment.id}>
                <header>
                  <div className="detail-comment-author">
                    <span className="detail-comment-avatar" aria-hidden="true">
                      <UserRound size={17} />
                      {comment.avatarUrl ? (
                        <img
                          src={comment.avatarUrl}
                          alt=""
                          onError={(event) => event.currentTarget.remove()}
                        />
                      ) : null}
                    </span>
                    <strong title={comment.name}>{comment.name}</strong>
                  </div>
                  <CommentRiskBadge comment={comment} />
                </header>
                <div className="detail-comment-body">
                  <CommentBody comment={comment} />
                </div>
                <footer>
                  <time>{comment.region || "未知地区"} · {comment.time}</time>
                  <span>
                    <button type="button" onClick={() => void handleLinkComment(comment)}>
                      <Link2 size={13} />
                      关联
                    </button>
                    <ProfileInvestigationButton onInvestigate={() => handleAnalyzeCommentUser(comment)} />
                  </span>
                </footer>
              </article>
            )) : (
              <div className="detail-comments-empty">暂无可审核评论</div>
            )}
          </div>
          <IconButton type="button" className="detail-comment-arrow next" aria-label="向右查看评论" onClick={() => scrollComments(1)} disabled={!comments.length}>
            <ChevronRight size={19} />
          </IconButton>
        </div>
      </section>

      {commentsDrawerOpen ? (
        <CommentReviewDrawer
          comments={comments}
          total={comments.length}
          onClose={() => setCommentsDrawerOpen(false)}
          onLinkComment={handleLinkComment}
          onAnalyzeCommentUser={handleAnalyzeCommentUser}
        />
      ) : null}

      {!loading && !reportVersion && !postRef && !detail.report_snapshot && linkDraft && <FocusUserDialog key={`${getOutputKey(result)}:${linkDraft.kind}:${linkDraft.kind === "comment" ? linkDraft.context.source_comment_id : "publisher"}`} draft={linkDraft} onCancel={() => setLinkDraft(null)}
        onSaved={(saved) => { setLinkDraft(null); setCommentsDrawerOpen(false); setSavedLink(saved); }} />}
      {savedLink && <FocusUserNotice saved={savedLink} onClose={() => setSavedLink(null)} />}
      {toast ? <Toast message={toast.message} tone={toast.tone} /> : null}
    </main>
  );
}

function CommentPicture({ url, index }: { url: string; index: number }) {
  const [failed, setFailed] = useState(false);
  if (failed) return <span className="detail-comment-picture-unavailable">图片暂不可用</span>;
  return (
    <a href={url} target="_blank" rel="noopener noreferrer" aria-label={`查看评论图片 ${index + 1}`}>
      <img src={url} alt={`评论图片 ${index + 1}`} loading="lazy" referrerPolicy="no-referrer" onError={() => setFailed(true)} />
    </a>
  );
}

function CommentBody({ comment }: { comment: DetailComment }) {
  return <>
    {comment.content && <p dir="auto" title={comment.content}>{comment.content}</p>}
    {comment.translation && <p className="detail-comment-translation" dir="auto">译文：{comment.translation}</p>}
    {comment.pictures.length > 0 && (
      <div className="detail-comment-pictures">
        {comment.pictures.map((url, index) => <CommentPicture key={url} url={url} index={index} />)}
      </div>
    )}
    {comment.raw.coverage_summary?.description && <p>{comment.raw.coverage_summary.description}</p>}
    {confirmedFindings(comment.raw).map(finding => <p key={finding.evidence_id}>已确认风险 · {finding.rule_id} · {finding.reason} {finding.visual_quote} {finding.frame_ids?.join("、")}</p>)}
    {comment.raw.media_audits?.filter(media => media.audit_status !== "completed").map(media => <p key={media.resource_id}>附件未完成：{media.error || media.reason || "未取得有效审核结果"}</p>)}
    {comment.auditStatus === "failed" && <p className="detail-comment-audit-failed">本条未完成审核，不计为 0 分</p>}
  </>;
}

export function CommentRiskBadge({ comment }: { comment: DetailComment }) {
  const status = evidenceStatus(comment.riskLevel);
  let label = comment.auditStatus === "failed" ? "审核失败" : "未审核";
  if (comment.auditStatus === "image_unreviewed") label = "图片未审核";
  if (comment.riskScore !== null) {
    label = `${comment.riskScore}分 · ${status.label.replace("证据", "")}`;
  }
  const tone = comment.riskScore !== null ? status.tone : "pending";
  return <><span className={`detail-comment-risk status-${tone}`}>{label}</span>{comment.auditStatus === "failed" && comment.riskScore !== null && <span className="detail-comment-risk status-pending">审核失败</span>}</>;
}

type CommentRiskFilter = "all" | "high" | "medium" | "review" | "safe" | "failed";

export function matchesCommentRisk(comment: DetailComment, filter: CommentRiskFilter) {
  const tone = comment.riskScore !== null ? evidenceStatus(comment.riskLevel).tone : "pending";
  return filter === "all" || (filter === "failed" ? comment.auditStatus === "failed" : tone === filter);
}

function CommentReviewDrawer({
  comments,
  total,
  onClose,
  onLinkComment,
  onAnalyzeCommentUser
}: {
  comments: DetailComment[];
  total: number;
  onClose: () => void;
  onLinkComment: (comment: DetailComment) => Promise<void>;
  onAnalyzeCommentUser: (comment: DetailComment) => Promise<void>;
}) {
  const [query, setQuery] = useState("");
  const [riskFilter, setRiskFilter] = useState<CommentRiskFilter>("all");
  const normalizedQuery = query.trim().toLocaleLowerCase("zh-CN");
  const filteredComments = useMemo(() => comments.filter((comment) => {
    if (!matchesCommentRisk(comment, riskFilter)) return false;
    if (!normalizedQuery) return true;
    return [comment.name, comment.content, comment.translation, comment.region]
      .some((value) => value.toLocaleLowerCase("zh-CN").includes(normalizedQuery));
  }), [comments, normalizedQuery, riskFilter]);

  useEffect(() => {
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === "Escape") onClose();
    };
    window.addEventListener("keydown", closeOnEscape);
    return () => {
      document.body.style.overflow = previousOverflow;
      window.removeEventListener("keydown", closeOnEscape);
    };
  }, [onClose]);

  return (
    <div className="detail-comments-drawer-backdrop" role="presentation" onMouseDown={(event) => {
      if (event.currentTarget === event.target) onClose();
    }}>
      <aside className="detail-comments-drawer" role="dialog" aria-modal="true" aria-labelledby="detail-comments-drawer-title">
        <header className="detail-comments-drawer-header">
          <div>
            <h2 id="detail-comments-drawer-title">全部评论</h2>
            <span>{total.toLocaleString("zh-CN")} 条</span>
          </div>
          <IconButton type="button" aria-label="关闭全部评论" onClick={onClose}>
            <X size={19} />
          </IconButton>
        </header>

        <div className="detail-comments-drawer-toolbar">
          <label className="detail-comments-drawer-search">
            <Search size={15} aria-hidden="true" />
            <input
              type="search"
              value={query}
              placeholder="搜索用户或评论内容"
              aria-label="搜索用户或评论内容"
              onChange={(event) => setQuery(event.target.value)}
            />
          </label>
          <select value={riskFilter} aria-label="按评论风险筛选" onChange={(event) => setRiskFilter(event.target.value as CommentRiskFilter)}>
            <option value="all">全部风险</option>
            <option value="high">高危</option>
            <option value="medium">中危</option>
            <option value="review">待复核</option>
            <option value="safe">无风险</option>
            <option value="failed">审核失败</option>
          </select>
          <span>{filteredComments.length.toLocaleString("zh-CN")} 条结果</span>
        </div>

        <div className="detail-comments-drawer-list">
          {filteredComments.length ? filteredComments.map((comment) => {
            return (
              <article className="detail-comments-drawer-row" key={comment.id}>
                <div className="detail-comments-drawer-author">
                  <strong title={comment.name}>{comment.name}</strong>
                  <span>{comment.region || "未知地区"}</span>
                  <time>{comment.time}</time>
                </div>
                <div className="detail-comments-drawer-copy">
                  <CommentBody comment={comment} />
                </div>
                <div className="detail-comments-drawer-side">
                  <CommentRiskBadge comment={comment} />
                  <div>
                    <button type="button" onClick={() => void onLinkComment(comment)}>
                      <Link2 size={13} />
                      关联
                    </button>
                    <ProfileInvestigationButton onInvestigate={() => onAnalyzeCommentUser(comment)} />
                  </div>
                </div>
              </article>
            );
          }) : (
            <div className="detail-comments-drawer-empty">没有符合条件的评论</div>
          )}
        </div>
      </aside>
    </div>
  );
}

function EvidenceDetail({
  evidence,
  group,
  index,
  jobId,
  comment,
  onLinkComment,
  onAnalyzeCommentUser,
  onPlayAt,
  hasVideo
}: {
  evidence: AuditEvidenceGroupItem;
  group: AuditEvidenceGroup;
  index: number;
  jobId: string;
  comment: DetailComment | null;
  onLinkComment: (comment: DetailComment) => Promise<void>;
  onAnalyzeCommentUser: (comment: DetailComment) => Promise<void>;
  onPlayAt: (seconds: number) => void;
  hasVideo: boolean;
}) {
  const type = normalizeEvidenceType(group.type || evidence.primary_modality || evidence.source || "") || "text";
  const library = firstText(evidence.risk_library_label, group.risk_libraries?.map((item) => item.label).filter(Boolean).join("、"), "--");
  const content = firstText(evidence.content, evidence.text, evidence.ocr_text_zh, evidence.ocr_text, "--");
  const explanation = firstText(evidence.hit_explanation, evidence.reason, evidence.context, "暂无风险原因");
  const status = evidenceStatus(evidence.evidence_risk_level);
  const assetUrl = resolveMediaUrl(jobId, firstText(
    evidence.frame_asset_rel,
    evidence.asset_rel,
    evidence.review_sheet_rel,
    evidence.local_path,
    evidence.url
  ));
  const frameRange = frameTimeRange(evidence);
  const start = type === "ocr" ? frameRange.start : evidenceSeconds(evidence.start) ?? evidenceSeconds(evidence.timestamp);
  const end = type === "ocr" ? frameRange.end : evidenceSeconds(evidence.end);
  const position = type === "vision" || type === "ocr"
    ? formatFramePosition(evidence)
    : firstText(evidence.position, evidence.source_label, evidence.source, "--");
  const ocrContext = formatOcrContext(evidence.ocr_context);
  const ocrOriginal = firstText(evidence.ocr_text, ocrContextText(evidence.ocr_context, "source_text"), evidence.text, "--");
  const ocrTranslation = firstText(evidence.ocr_text_zh, evidence.translation_zh, ocrContextText(evidence.ocr_context, "translation_zh"), evidence.text_zh, "--");
  const evidenceTitle = firstText(evidence.evidence_type, `${evidenceLabel(type)}命中`);
  const commentId = firstText(comment?.id, evidence.comment_id, evidence.id?.replace(/^comment:/, ""), "--");
  const commentName = firstText(comment?.name, evidence.nickname, "评论用户");

  return (
    <article className="detail-evidence-item">
      <header>
        <strong>{index + 1}. {evidenceTitle}</strong>
        <div className="detail-evidence-header-actions">
          {type === "comment" && comment ? (
            <>
              <button type="button" onClick={() => void onLinkComment(comment)}>
                <Link2 size={13} />
                关联
              </button>
              <ProfileInvestigationButton onInvestigate={() => onAnalyzeCommentUser(comment)} />
            </>
          ) : null}
          <span className={`detail-evidence-status status-${status.tone}`}>{status.label}</span>
        </div>
      </header>
      {assetUrl && (type === "vision" || type === "ocr") ? (
        <img className="detail-evidence-frame" src={assetUrl} alt={position || "命中视频帧"} />
      ) : null}
      <dl>
        <div>
          <dt>风险库</dt>
          <dd>{library}</dd>
        </div>
        {type === "ocr" ? (
          <>
            {ocrContext ? <div><dt>帧上下文</dt><dd>{ocrContext}</dd></div> : null}
            <div><dt>OCR 原文</dt><dd>{ocrOriginal}</dd></div>
            <div><dt>中文译文</dt><dd>{ocrTranslation}</dd></div>
          </>
        ) : null}
        {type === "asr" ? (
          <>
            <div><dt>时间范围</dt><dd>{formatEvidenceRange(evidence.start, evidence.end)}</dd></div>
            <div><dt>Dolphin</dt><dd>{firstText(evidence.source_text_dolphin, content)}</dd></div>
            <div><dt>MMS 复核</dt><dd>{firstText(evidence.source_text_mms, "未触发或无可对齐文本")}</dd></div>
            <div><dt>中文译文</dt><dd>{firstText(evidence.translation_zh, "--")}</dd></div>
            {evidence.asr_consistency ? <div><dt>一致性</dt><dd>{evidence.asr_consistency}</dd></div> : null}
          </>
        ) : null}
        {type === "comment" ? (
          <>
            <div><dt>评论用户</dt><dd>{commentName}</dd></div>
            <div><dt>评论ID</dt><dd>{commentId}</dd></div>
            <div><dt>评论原文</dt><dd>{content}</dd></div>
            {evidence.translation_zh ? <div><dt>中文译文</dt><dd>{evidence.translation_zh}</dd></div> : null}
            {comment && comment.pictures.length > 0 ? (
              <div>
                <dt>评论图片</dt>
                <dd>
                  <div className="detail-comment-pictures">
                    {comment.pictures.map((url, pictureIndex) => <CommentPicture key={url} url={url} index={pictureIndex} />)}
                  </div>
                  {comment.raw.coverage_summary?.description ? <p>{comment.raw.coverage_summary.description}</p> : null}
                </dd>
              </div>
            ) : null}
          </>
        ) : null}
        {type === "text" || type === "vision" ? <div><dt>{type === "vision" ? "画面描述" : "原文"}</dt><dd>{content}</dd></div> : null}
        {type === "text" && evidence.translation_zh ? <div><dt>中文译文</dt><dd>{evidence.translation_zh}</dd></div> : null}
        <div>
          <dt>风险原因</dt>
          <dd>{explanation}</dd>
        </div>
        <div className="detail-evidence-inline">
          <dt>位置</dt>
          <dd>{position || "--"}</dd>
        </div>
      </dl>
      {(type === "asr" || (type === "ocr" && hasVideo)) && start !== null ? (
        <button className="detail-evidence-play" type="button" onClick={() => onPlayAt(start)}>
          <Play size={14} />
          从 {formatEvidenceTime(start)} 播放{end !== null && end > start ? `，至 ${formatEvidenceTime(end)}` : ""}
        </button>
      ) : null}
    </article>
  );
}

async function loadOutputDetail(taskId: string, outputId: string): Promise<AuditResultDetail> {
  if (/^\d+$/.test(outputId)) {
    try {
      return await fetchAuditResultDetail(outputId, taskId);
    } catch {
      // Fall back to the task result list below for non-numeric or stale route ids.
    }
  }

  const payload = await fetchAuditResults({ jobId: taskId, limit: 1000, sort: "latest", compact: true });
  const matched = (payload.items || []).find((result) => {
    return getOutputKey(result) === outputId || String(result.audit_result_id || result.id || "") === outputId;
  });
  if (!matched) {
    throw new Error("未找到该风险内容");
  }
  const resultId = matched.audit_result_id || matched.id;
  if (resultId) {
    try {
      return await fetchAuditResultDetail(resultId, taskId);
    } catch {
      return { audit_result: matched, evidence_groups: buildFallbackGroups(matched), is_historical_config: false };
    }
  }
  return { audit_result: matched, evidence_groups: buildFallbackGroups(matched), is_historical_config: false };
}

function normalizeEvidenceGroups(detail: AuditResultDetail | null): AuditEvidenceGroup[] {
  if (detail && isNoRiskOutput(detail.audit_result)) {
    return evidenceTabs.map((tab) => emptyGroup(tab.type));
  }
  const rawGroups = detail?.evidence_groups?.length ? detail.evidence_groups : detail ? buildFallbackGroups(detail.audit_result) : [];
  const byType = new Map<EvidenceType, AuditEvidenceGroup>();
  rawGroups.forEach((group) => {
    const type = normalizeEvidenceType(group.type || group.id || "");
    if (!type) return;
    const resultRiskLevel = detail?.audit_result.risk_level || "";
    const items = sortEvidenceByRisk(
      (group.items || [])
        .map((item) => {
          const itemRiskLevel = item.evidence_risk_level || item.risk_level;
          if (itemRiskLevel || !isRiskEvidenceLevel(resultRiskLevel)) return item;
          return { ...item, evidence_risk_level: resultRiskLevel };
        })
        .filter((item) => isRiskEvidenceLevel(item.evidence_risk_level || item.risk_level))
    );
    byType.set(type, {
      ...group,
      type,
      label: group.label || evidenceLabel(type),
      count: items.length,
      items
    });
  });
  return evidenceTabs.map((tab) => byType.get(tab.type) || emptyGroup(tab.type));
}

function buildFallbackGroups(result: AuditResult): AuditEvidenceGroup[] {
  const buckets = new Map<EvidenceType, AuditEvidenceGroupItem[]>();
  (result.evidence_items || []).forEach((item, index) => {
    if (!isRiskEvidenceLevel(item.evidence_risk_level)) return;
    const type = normalizeEvidenceType(item.primary_modality || item.modality || item.source || "text") || "text";
    const next: AuditEvidenceGroupItem = {
      ...item,
      id: item.id || item.evidence_id || `${type}-${index}`,
      title: item.reason || "风险证据",
      content: item.text || item.ocr_text_zh || item.ocr_text || "",
      hit_explanation: item.reason || "",
      position: item.source_label || item.source || "",
      risk_library_label: item.risk_library_label,
      evidence_risk_level: item.evidence_risk_level
    };
    buckets.set(type, [...(buckets.get(type) || []), next]);
  });
  return evidenceTabs.map((tab) => {
    const items = buckets.get(tab.type) || [];
    return { id: tab.type, type: tab.type, label: evidenceLabel(tab.type), count: items.length, items };
  });
}

function emptyGroup(type: EvidenceType): AuditEvidenceGroup {
  return { id: type, type, label: evidenceLabel(type), count: 0, items: [], confidence: "待确认" };
}

function collectOriginalMedia(result: AuditResult, item: TaskOutputItem): MediaItem[] {
  const jobId = String(result.job_id || "");
  const images: MediaItem[] = [];
  const videos: MediaItem[] = [];
  const seen = new Set<string>();

  const add = (bucket: MediaItem[], type: "image" | "video", label: string, path: unknown, caption = "") => {
    const url = resolveMediaUrl(jobId, String(path || ""));
    if (!url || seen.has(url)) return;
    seen.add(url);
    bucket.push({ id: `${type}-${bucket.length}-${url}`, type, label, url, caption: compactText(caption, 120) });
  };

  (result.evidence_index?.video_units || []).forEach((unit, index) => {
    add(videos, "video", `视频 ${index + 1}`, firstText(unit.asset_rel, unit.local_path, unit.path, unit.url, unit.video_url, unit.video_play_url, unit.video_download_url), unit.transcript_summary || "");
  });
  (result.video_results || []).forEach((video, index) => {
    add(videos, "video", `视频 ${videos.length + index + 1}`, firstText(video.asset_rel, video.local_path, video.url), video.transcript?.text || "");
  });

  (result.evidence_index?.image_units || []).forEach((image, index) => {
    add(images, "image", `图 ${index + 1}`, firstText(image.asset_rel, image.local_path, image.url), image.visual_summary || image.benign_context || "");
  });
  (result.image_analyses || []).forEach((image, index) => {
    add(images, "image", `图 ${images.length + index + 1}`, firstText(image.asset_rel, image.local_path, image.original_path, image.url), image.visual_summary || image.ocr_text || "");
  });
  recordArray(result.risk_images).forEach((image, index) => {
    add(images, "image", `图 ${images.length + index + 1}`, firstText(recordText(image, "asset_rel"), recordText(image, "local_path"), recordText(image, "path"), recordText(image, "url")), firstText(recordText(image, "summary"), recordText(image, "reason")));
  });

  if (!videos.length && !images.length && item.thumbnailUrl) {
    add(images, "image", "内容缩略图", item.thumbnailUrl);
  }

  return videos.length ? videos : images;
}

function buildOriginalText(result: AuditResult) {
  const title = firstText(result.title, result.evidence_index?.text_context?.title);
  const desc = firstText(result.desc, result.evidence_index?.text_context?.desc);
  if (title && desc && title !== desc) {
    return `标题：${title}\n正文：${desc}`;
  }
  return desc || title || "";
}

function buildTranslatedText(result: AuditResult) {
  const title = firstText(result.title_zh, result.evidence_index?.text_context?.title_zh);
  const desc = firstText(result.desc_zh, result.evidence_index?.text_context?.desc_zh);
  if (title && desc && title !== desc) {
    return `标题：${title}\n正文：${desc}`;
  }
  return desc || title || "";
}

function buildTranscript(result: AuditResult): DetailTranscript {
  const sourceParts: string[] = [];
  const translationParts: string[] = [];
  const sourceSeen = new Set<string>();
  const translationSeen = new Set<string>();
  const append = (bucket: string[], seen: Set<string>, value: unknown) => {
    const text = String(value || "").trim();
    if (!text || seen.has(text)) return;
    seen.add(text);
    bucket.push(text);
  };

  (result.video_results || []).forEach((video) => {
    const transcript = video.transcript;
    if (!transcript) return;
    append(sourceParts, sourceSeen, transcript.text);
    append(translationParts, translationSeen, firstText(transcript.text_zh, transcript.translation?.text));
  });

  const needsSourceFallback = sourceParts.length === 0;
  const needsTranslationFallback = translationParts.length === 0;
  const appendSegment = (segment: Record<string, unknown>) => {
    if (needsSourceFallback) append(sourceParts, sourceSeen, firstText(segment.source_text_dolphin, segment.source_text, segment.text));
    if (needsTranslationFallback) append(translationParts, translationSeen, firstText(segment.translation_zh, segment.text_zh));
  };
  recordArray(result.asr_segments).forEach(appendSegment);
  recordArray(result.evidence_index?.asr_segments).forEach(appendSegment);
  (result.evidence_items || [])
    .filter((item) => normalizeEvidenceType(item.primary_modality || item.modality || item.source || "") === "asr")
    .forEach((item) => {
      const record = item as Record<string, unknown>;
      if (needsSourceFallback) append(sourceParts, sourceSeen, firstText(record.source_text_dolphin, item.text));
      if (needsTranslationFallback) append(translationParts, translationSeen, item.translation_zh);
    });

  return {
    source: sourceParts.join("\n\n"),
    translation: translationParts.join("\n\n")
  };
}

function commentPictures(value: AuditComment["pictures"], mediaAudits: AuditComment["media_audits"], jobId: string): string[] {
  // The crawler stores comma-delimited URLs. A comma inside a signed URL is significant.
  let candidates: unknown = value;
  if (typeof value === "string") {
    try {
      candidates = JSON.parse(value);
    } catch {
      candidates = value.split(/,\s*(?=https?:\/\/)/i);
    }
  }
  if (!Array.isArray(candidates)) return [];
  const urls = new Set<string>();
  // Execution records one receipt per source attachment, including failures.
  // Pair before filtering/deduplication; an incomplete list cannot establish that mapping.
  const alignedMedia = mediaAudits?.length === candidates.length ? mediaAudits : [];
  for (const [index, candidate] of candidates.entries()) {
    if (typeof candidate !== "string") continue;
    const url = candidate.trim();
    try {
      const parsed = new URL(url);
      if (parsed.protocol === "https:" || parsed.protocol === "http:") {
        const media = alignedMedia[index];
        const preview = media?.source_format === "HEIC" && media.coverage === "primary_image" && media.asset_rel
          && (jobId || media.asset_rel.startsWith("/api/"))
          ? resolveMediaUrl(jobId, media.asset_rel) : "";
        urls.add(preview || parsed.href);
      }
    } catch {
      continue;
    }
  }
  return [...urls];
}

function confirmedFindings(comment: AuditComment) {
  return comment.media_contract_version === "comment-media-v1"
    ? (comment.findings || []).filter(f => f.audit_status === "completed"
      && f.comment_id === comment.comment_id && f.rule_id
      && f.evidence_id.startsWith(`comment:${comment.comment_id}/finding:`)
      && ["low", "medium", "high"].includes(f.risk_level)) : [];
}

export function normalizeComments(comments: AuditComment[], jobId = ""): DetailComment[] {
  return comments
    .flatMap((comment, index) => {
      const content = firstText(comment.content, comment.text, comment.source_text);
      const translation = firstText(comment.translation_zh);
      const pictures = commentPictures(comment.pictures, comment.media_contract_version === "comment-media-v1" ? comment.media_audits : [], jobId);
      if (!content && !translation && pictures.length === 0) return [];
      const auditStatus = !content && pictures.length > 0 && comment.audit_source === "local_empty"
        ? "image_unreviewed"
        : firstText(comment.audit_status, "pending");
      const name = firstText(comment.nickname, comment.user_name, comment.user_unique_id, comment.short_user_id, comment.user_id, "评论用户");
      const rawIdentity = firstText(comment.sec_uid, comment.user_id, comment.user_unique_id, comment.short_user_id, name);
      const rank: Record<string, number> = { low: 30, medium: 60, high: 90 };
      const child = confirmedFindings(comment).sort((a, b) => rank[b.risk_level] - rank[a.risk_level])[0];
      const riskScore = child ? rank[child.risk_level] : auditStatus === "completed" && comment.risk_score != null && Number.isFinite(Number(comment.risk_score))
        ? Number(comment.risk_score)
        : null;
      return [{
        id: firstText(comment.comment_id, String(comment.id || ""), `${index}`),
        name,
        avatarUrl: firstText(comment.avatar),
        region: firstText(comment.ip_location, "未知地区"),
        content,
        time: formatCommentTime(comment.create_time || comment.created_at || comment.time || ""),
        profileUrl: commentProfileUrl(comment),
        rawIdentity,
        translation,
        pictures,
        auditStatus,
        riskScore,
        riskLevel: firstText(child?.risk_level, comment.risk_level, riskScore !== null ? "none" : "unknown"),
        raw: comment
      }];
    })
    .sort((left, right) => (right.riskScore ?? -1) - (left.riskScore ?? -1));
}

function resolveEvidenceComment(evidence: AuditEvidenceGroupItem, comments: DetailComment[]): DetailComment | null {
  const commentId = firstText(evidence.comment_id, evidence.id?.startsWith("comment:") ? evidence.id.slice(8).split("/finding:")[0] : "");
  if (commentId) return comments.find((comment) => comment.id === commentId) || null;
  const exactMatch = comments.find((comment) => comment.id === evidence.id);
  if (exactMatch) return exactMatch;

  const content = firstText(evidence.content, evidence.text);
  const matches = content ? comments.filter((comment) => comment.content === content) : [];
  return matches.length === 1 ? matches[0] : null;
}

function buildCommentRelationContext(result: AuditResult, comment: DetailComment) {
  return {
    source: "comment_user_analysis",
    parent_audit_result_id: Number(result.audit_result_id || result.id || 0),
    source_job_id: result.job_id || "",
    source_comment_id: comment.id,
    suspect_platform: platformCode(result.platform || stringField(result.author || {}, "platform")),
    suspect_display_name: comment.name,
    suspect_profile_url: comment.profileUrl,
    suspect_raw_identity: comment.rawIdentity,
    source_comment_text: comment.content,
    source_risk_content: comment.content || result.summary || result.desc || ""
  };
}

function resolveMediaUrl(jobId: string, value: string) {
  const text = value.trim();
  if (!text) return "";
  if (/^https?:\/\//i.test(text) || text.startsWith("/api/")) return text;
  if (!jobId) return text;
  const marker = `/outputs/${jobId}/`;
  const path = text.includes(marker) ? text.split(marker, 2)[1] : text.replace(/^\/+/, "");
  return `/api/jobs/${encodeURIComponent(jobId)}/assets?path=${encodeURIComponent(path)}`;
}

function normalizeEvidenceType(value: string): EvidenceType | null {
  const text = value.toLowerCase();
  if (text.includes("ocr") || text.includes("image")) return "ocr";
  if (text.includes("asr") || text.includes("audio")) return "asr";
  if (text.includes("comment")) return "comment";
  if (text.includes("vision") || text.includes("frame") || text.includes("video")) return "vision";
  if (text.includes("text") || text.includes("title") || text.includes("desc")) return "text";
  return null;
}

function evidenceLabel(type: EvidenceType) {
  return evidenceTabs.find((tab) => tab.type === type)?.label || "证据";
}

function evidenceStatus(level = "") {
  const normalized = level.toLowerCase();
  if (normalized === "high" || normalized === "高危") return { label: "高风险证据", tone: "high" };
  if (normalized === "medium" || normalized === "中危") return { label: "中风险证据", tone: "medium" };
  if (normalized === "low" || normalized === "review" || normalized === "待复核") return { label: "低风险证据", tone: "review" };
  return { label: "无风险证据", tone: "safe" };
}

function isRiskEvidenceLevel(level: unknown) {
  const normalized = String(level || "").trim().toLowerCase();
  return ["low", "medium", "high", "review", "低危", "中危", "高危", "待复核"].includes(normalized);
}

function sortEvidenceByRisk(items: AuditEvidenceGroupItem[]) {
  return items
    .map((item, index) => ({ item, index }))
    .sort((left, right) => {
      const levelDifference = evidenceRiskRank(right.item.evidence_risk_level || right.item.risk_level)
        - evidenceRiskRank(left.item.evidence_risk_level || left.item.risk_level);
      return levelDifference || left.index - right.index;
    })
    .map(({ item }) => item);
}

function evidenceRiskRank(level: unknown) {
  const normalized = String(level || "").trim().toLowerCase();
  if (["high", "高危", "高风险"].includes(normalized)) return 3;
  if (["medium", "中危", "中风险"].includes(normalized)) return 2;
  if (["low", "review", "低危", "低风险", "待复核"].includes(normalized)) return 1;
  return 0;
}

function riskTone(level: RiskLevel) {
  if (level === "高危") return "high";
  if (level === "中危") return "medium";
  if (level === "待复核") return "review";
  return "safe";
}

function riskIcon(level: RiskLevel) {
  if (level === "高危") return <ShieldAlert size={25} />;
  if (level === "中危") return <CircleAlert size={25} />;
  if (level === "待复核") return <Clock3 size={25} />;
  return <ShieldCheck size={25} />;
}

function getPublishedAt(result: AuditResult) {
  if (result.report_snapshot_source) {
    const publishedAt = stringField(result, "published_at");
    return publishedAt ? formatDetailDateTime(publishedAt) : "--";
  }
  const direct = firstText(
    stringField(result, "publish_time"),
    stringField(result, "published_at"),
    stringField(result, "created_time"),
    stringField(result, "time")
  );
  return direct ? formatDetailDateTime(direct) : "--";
}

function formatCommentTime(value: string | number | undefined) {
  if (!value) return "--";
  if (typeof value === "number" || /^\d+$/.test(String(value))) {
    const numeric = Number(value);
    const timestamp = numeric > 10_000_000_000 ? numeric : numeric * 1000;
    const date = new Date(timestamp);
    if (Number.isFinite(date.getTime())) {
      return `${String(date.getMonth() + 1).padStart(2, "0")}-${String(date.getDate()).padStart(2, "0")} ${String(date.getHours()).padStart(2, "0")}:${String(date.getMinutes()).padStart(2, "0")}`;
    }
  }
  return formatDetailDateTime(String(value));
}

function formatOcrContext(context: AuditEvidenceGroupItem["ocr_context"]) {
  if (!Array.isArray(context)) return "";
  return context
    .filter((item) => item && typeof item === "object")
    .map((item) => {
      const frameIds = Array.isArray(item.frame_ids) ? item.frame_ids.map(String).join("、") : "";
      const time = formatEvidenceRange(item.start, item.end);
      return time === "--" ? `时间未知${frameIds ? `（关键帧 ${frameIds}）` : ""}` : time;
    })
    .filter(Boolean)
    .join("\n\n");
}

function ocrContextText(context: AuditEvidenceGroupItem["ocr_context"], key: "source_text" | "translation_zh") {
  // Legacy records can store recognized text only on the context items.
  // Keep source and translation separate; a translation is never OCR original.
  return recordArray(context).map((item) => recordText(item, key).trim()).filter(Boolean).join("\n\n");
}

function platformCode(value: string) {
  const text = value.toLowerCase();
  if (text.includes("douyin") || text === "dy" || value.includes("抖音")) return "dy";
  if (text.includes("kuaishou") || text === "ks" || value.includes("快手")) return "ks";
  return "xhs";
}

function compactText(value: string, maxLength: number) {
  const normalized = String(value || "").replace(/\s+/g, " ").trim();
  return normalized.length > maxLength ? `${normalized.slice(0, maxLength)}...` : normalized;
}

function firstText(...values: Array<unknown>) {
  for (const value of values) {
    const text = String(value || "").trim();
    if (text) return text;
  }
  return "";
}

function stringField(source: object, key: string) {
  const value = (source as Record<string, unknown>)[key];
  return typeof value === "string" || typeof value === "number" ? String(value) : "";
}

function recordArray(value: unknown): Array<Record<string, unknown>> {
  return Array.isArray(value) ? value.filter((item): item is Record<string, unknown> => Boolean(item) && typeof item === "object" && !Array.isArray(item)) : [];
}

function recordText(source: Record<string, unknown>, key: string) {
  const value = source[key];
  return typeof value === "string" || typeof value === "number" ? String(value) : "";
}
