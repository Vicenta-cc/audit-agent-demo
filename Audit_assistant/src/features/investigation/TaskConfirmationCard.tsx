import { UploadFileSummary } from "./UploadFileSummary";
import { RelevanceScopeEditor } from "./RelevanceScopeEditor";
import { AlertTriangle, Edit3, ExternalLink, FileText, Play, ShieldCheck } from "lucide-react";
import type { TaskDraft } from "../../types/investigation";
import type { ConfirmationPreview } from "../../types/investigationCreation";
import {
  buildConfirmationCardView,
  formatConfirmationBlockerMessage,
  formatCreationErrorMessage
} from "./confirmationView";

interface TaskConfirmationCardProps {
  draft: TaskDraft;
  onOpenConfig: () => void;
  onStartExecution: () => void;
  preview?: ConfirmationPreview;
  onOpenKeywordEditor?: () => void;
  isConfirming?: boolean;
  isReadOnly?: boolean;
  onSaveRelevanceScope?: (targetText: string, operationId: string, clarificationTargetText?: string) => Promise<void>;
  relevanceScopeDisabled?: boolean;
  error?: string;
}

export function TaskConfirmationCard({
  draft,
  onOpenConfig,
  onStartExecution,
  preview,
  onOpenKeywordEditor,
  isConfirming = false,
  isReadOnly = false,
  onSaveRelevanceScope,
  relevanceScopeDisabled,
  error = ""
}: TaskConfirmationCardProps) {
  const view = buildConfirmationCardView(draft, preview);

  return (
    <section className={`task-final-confirm-card${view.upload ? " is-upload" : ""}`} aria-label="最终任务确认卡">
      <div className="task-final-heading">
        <div>
          <span className="task-final-eyebrow"><ShieldCheck size={14} aria-hidden="true" />配置确认</span>
          <h3>{view.title}</h3>
        </div>
        <span className={`task-final-ready-state${view.upload && isReadOnly ? " is-history" : ""}`}>{view.upload && isReadOnly ? "历史配置" : "等待确认"}</span>
      </div>

      {view.mode !== "upload" ? <RelevanceScopeEditor preview={preview} onSave={onSaveRelevanceScope} disabled={relevanceScopeDisabled} /> : null}

      <div className="task-final-fields">
        {view.upload ? <UploadFileSummary upload={view.upload} /> : <div className="task-final-field">
          <span>采集平台</span>
          <strong>{view.platform}</strong>
        </div>}
        {view.upload ? <section className="task-upload-objective">
          <h4 className="task-upload-section-title">调查目标</h4>
          <p>{view.objective}</p>
          <p className="task-upload-scope-note">账号、评论和地域筛选不适用。</p>
        </section> : preview ? (
          <div className="task-final-field">
            <span>调查目标</span>
            <strong>{view.objective}</strong>
          </div>
        ) : null}
        {!view.upload ? <div className="task-final-field">
          <span>{view.mode === "detail" ? "目标作品 URL" : view.mode === "creator" ? "创作者主页" : "最终搜索词"}</span>
          <div className="task-final-term-summary">
            <strong style={view.mode === "detail" ? { overflowWrap: "anywhere", minWidth: 0 } : undefined}>{view.mode === "detail" && /^https:\/\/www\.douyin\.com\/video\/\d+$/.test(view.termsOrCreator || "")
              ? <a href={view.termsOrCreator} target="_blank" rel="noopener noreferrer" style={{ color: "inherit" }}>{view.termsOrCreator}</a>
              : view.termsOrCreator}</strong>
            {preview?.mode === "search" && onOpenKeywordEditor ? (
              <button type="button" onClick={onOpenKeywordEditor}>
                <Edit3 size={14} aria-hidden="true" /> 编辑主题与变体
              </button>
            ) : null}
          </div>
        </div> : null}
        {view.searchTermsNotice ? (
          <div className="task-final-field">
            <span>搜索词上限</span>
            <strong>{view.searchTermsNotice}</strong>
          </div>
        ) : null}
        {preview ? (
          <>
            <div className="task-final-field">
              <span>审核规则</span>
              <strong>
                {view.ruleSet}
              </strong>
            </div>
            {!view.upload ? <><div className="task-final-field">
              <span>{view.mode === "detail" ? "调查范围" : "召回方式"}</span>
              <strong>
                {view.recallStrategy}
              </strong>
            </div>
            <div className="task-final-field">
              <span>采集数量</span>
              <strong>{view.mode === "detail" ? "仅采集指定的 1 条作品" : `预计最多采集 ${preview.estimated_max_contents ?? preview.max_notes} 条`}；实际采集内容全部自动审核</strong>
            </div>
            {preview.max_posts_per_keyword !== undefined ? (
              <div className="task-final-field">
                <span>采集范围</span>
                <strong>{view.mode === "detail" ? "仅指定作品 1 条" : `${preview.mode === "creator" ? "本任务最多" : "每词最多"} ${preview.max_posts_per_keyword} 条`}；每帖最多 {preview.max_comments_per_post} 条评论；{preview.get_sub_comment ? "含楼中楼" : "仅一级评论"}</strong>
              </div>
            ) : null}</> : null}
          </>
        ) : null}
      </div>


      {view.mode === "detail" && preview?.effective_parameters ? <p aria-label="本次审核范围">
        {preview.effective_parameters.collect_media
          ? "本次将审核正文、实收评论及视频画面与声音；审核结果以实际完成情况为准。"
          : "本次仅审核正文和实收评论，视频画面与声音不采集、不审核。"}
      </p> : null}

      {view.mode !== "upload" && preview?.effective_parameters ? <p aria-label="本次使用的统一设置">
        本次使用统一采集与分析设置：{preview.effective_parameters.max_items_per_minute} 条/分钟；
        实际采集内容全部自动审核。
        如需修改，请到左侧业务入口“采集与分析设置”；启动后本任务参数保持不变。
      </p> : null}

      {preview?.blockers.length ? (
        <div className="task-final-blockers" role="alert">
          {preview.blockers.map((blocker) => (
            <div key={`${blocker.code}-${blocker.resource_id}`}>
              <AlertTriangle size={15} aria-hidden="true" />
              <span>{formatConfirmationBlockerMessage(blocker.code, blocker.message)}</span>
            </div>
          ))}
          {view.rulesManagementUrl ? (
            <a href={view.rulesManagementUrl}>
              编辑/新增审核规则 <ExternalLink size={13} aria-hidden="true" />
            </a>
          ) : null}
        </div>
      ) : null}
      {error ? <p className="task-final-error" role="alert">{formatCreationErrorMessage(error)}</p> : null}

      {view.upload ? <p className="task-upload-footer-note">{isReadOnly ? "此为历史配置快照。" : "确认前可在对话中添加、移除或替换附件。"}</p> : null}
      <div className="task-final-actions">
        <button type="button" className="mt-button mt-button-secondary" onClick={onOpenConfig}>
          <FileText size={14} aria-hidden="true" />
          查看完整配置
        </button>
        <button
          type="button"
          className="mt-button mt-button-primary"
          onClick={onStartExecution}
          disabled={isReadOnly || !view.canConfirm || isConfirming}
        >
          <Play size={14} aria-hidden="true" />
          {isConfirming ? "确认中" : "确认并开始调查"}
        </button>
      </div>
    </section>
  );
}
