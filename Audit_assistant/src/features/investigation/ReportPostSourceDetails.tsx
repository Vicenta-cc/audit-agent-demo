import type { ReportPostDetail } from "../../types/reports";
import { useLocation, useNavigate } from "react-router-dom";
import { FileSearch } from "lucide-react";
import { reportAuditDetailPath } from "./m3AnalysisRecords";

/** Frozen source fields shared by the report and appendix detail drawers. */
export function ReportPostSourceDetails({ detail, reportVersionId }: { detail: ReportPostDetail; reportVersionId: string }) {
  const navigate = useNavigate();
  const location = useLocation();
  const auditPath = reportAuditDetailPath({
    taskId: detail.audit_source?.task_id,
    outputId: detail.audit_source?.output_id,
    reportVersionId,
    postRef: detail.post_ref
  });
  const evidence = detail.investigation_evidence;
  const published = detail.published_at ? new Date(detail.published_at) : null;
  const publishedLabel = published && !Number.isNaN(published.getTime())
    ? new Intl.DateTimeFormat("zh-CN", {
      year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit"
    }).format(published)
    : detail.published_at;

  return (
    <>
      {publishedLabel ? <p>发布时间：{publishedLabel}</p> : null}
      {auditPath ? <p><button type="button" className="mt-button mt-button-primary" onClick={() => navigate(auditPath, {
        state: { returnTo: `${location.pathname}${location.search}`, returnLabel: "调查报告", returnTitle: detail.title }
      })}><FileSearch size={16} />查看原审核记录</button></p> : null}
      {detail.source_url && /^https?:\/\//i.test(detail.source_url) ? (
        <a href={detail.source_url} target="_blank" rel="noopener noreferrer">打开原帖</a>
      ) : null}
      {evidence ? <section className="r31-drawer-section" aria-label="本次调查证据范围">
        <h3>本次调查证据</h3>
        <p style={{ overflowWrap: "anywhere" }}>目标作品：{evidence.target_url}</p>
        {evidence.captured_at ? <p>采集时间：{evidence.captured_at}</p> : null}
        <p>点赞 {evidence.interactions.like_count ?? "未知"} · 收藏 {evidence.interactions.collect_count ?? "未知"} · 分享 {evidence.interactions.share_count ?? "未知"} · 平台评论数 {evidence.interactions.comment_count ?? "未知"}</p>
        <p>本次实收评论：{evidence.collected_comment_count} 条；{evidence.collection_scope.collect_comments ? `最多采集 ${evidence.collection_scope.comment_limit} 条一级评论，${evidence.collection_scope.get_sub_comment ? "含楼中楼" : "仅一级评论"}` : "本次未开启评论采集"}。</p>
        <p>{evidence.analysis_scope.video_audited ? "本次已完成视频画面与声音审核。" : "本次未取得视频画面与声音审核结果。"}
          {evidence.analysis_scope.text_and_comments ? "本次已审核正文和实收评论。" : "正文和评论审核范围以本次审核记录为准。"}</p>
      </section> : null}
      {detail.original_text ? (
        <section className="r31-drawer-section"><h3>原文</h3><p>{detail.original_text}</p></section>
      ) : null}
      {detail.transcripts?.length ? (
        <section className="r31-drawer-section">
          <h3>已有语音转写</h3>
          {detail.transcripts.map((text, index) => <p key={index}>{text}</p>)}
        </section>
      ) : null}
    </>
  );
}
