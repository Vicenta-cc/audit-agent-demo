import { CheckCircle2, FolderOpen, Link2, X } from "lucide-react";
import { useEffect, useRef, useState, type FormEvent } from "react";
import { useNavigate } from "react-router-dom";
import { fetchMonitoredFolders, type FocusFolderList } from "../../services/focusUsers";
import { addPublisherToFocusUsers, linkCommentUserRelation } from "../../services/jobs";
import "../../styles/focus-link-flow.css";

export type FocusUserDraft = {
  accountName: string;
} & ({
  kind: "comment";
  commentName: string;
  context: { source_job_id: string; source_comment_id: string } & Record<string, unknown>;
} | {
  kind: "publisher";
  context: { source_job_id: string; audit_result_id: number };
});

export interface SavedFocusUser {
  kind: FocusUserDraft["kind"];
  accountId: string;
  accountName: string;
  commentName?: string;
  folderId: string;
  folderTitle: string;
}

export function FocusUserDialog({ draft, onCancel, onSaved }: {
  draft: FocusUserDraft;
  onCancel: () => void;
  onSaved: (result: SavedFocusUser) => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const input = useRef<HTMLTextAreaElement>(null);
  const [source, setSource] = useState<FocusFolderList | null>(null);
  const [title, setTitle] = useState("");
  const [error, setError] = useState("");
  const [retry, setRetry] = useState(0);
  const [saving, setSaving] = useState(false);
  const savingRef = useRef(false);
  const mounted = useRef(false);

  useEffect(() => {
    mounted.current = true;
    const element = dialog.current!;
    element.showModal();
    return () => { mounted.current = false; element.close(); };
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    setError("");
    void fetchMonitoredFolders(draft.context.source_job_id, controller.signal).then((result) => {
      if (controller.signal.aborted) return;
      setTitle(result.default_title || result.task_title);
      setSource(result);
    }).catch((cause) => {
      if (!controller.signal.aborted) setError(cause instanceof Error ? cause.message : "调查主题读取失败");
    });
    return () => controller.abort();
  }, [draft.context.source_job_id, retry]);

  useEffect(() => {
    if (source) {
      input.current?.focus();
      input.current?.select();
    }
  }, [source]);

  async function save(event: FormEvent) {
    event.preventDefault();
    if (!source || savingRef.current) return;
    savingRef.current = true;
    setSaving(true);
    setError("");
    try {
      const topicTitle = title.trim() || source.task_title;
      const { monitored_user_id, folder } = draft.kind === "comment"
        ? await linkCommentUserRelation(draft.context, topicTitle)
        : await addPublisherToFocusUsers(draft.context.audit_result_id, topicTitle);
      if (mounted.current) onSaved({
        kind: draft.kind, accountId: monitored_user_id, accountName: draft.accountName,
        commentName: draft.kind === "comment" ? draft.commentName : undefined,
        folderId: folder.id, folderTitle: folder.title
      });
    } catch (cause) {
      if (mounted.current) setError(cause instanceof Error ? cause.message : "关联保存失败，请重试");
    } finally {
      savingRef.current = false;
      if (mounted.current) setSaving(false);
    }
  }

  const folders = source?.items.filter((folder) => folder.id !== "unknown") ?? [];
  return <dialog ref={dialog} aria-labelledby="focus-link-heading" className="focus-link-dialog"
    onCancel={(event) => { event.preventDefault(); if (!savingRef.current) onCancel(); }}>
    <form onSubmit={save}>
      <header className="focus-link-heading"><Link2 size={19} /><h2 id="focus-link-heading">{draft.kind === "comment" ? "关联评论账号" : "加入重点用户"}</h2>
        <button type="button" disabled={saving} aria-label="关闭关联窗口" className="focus-link-icon" onClick={onCancel}><X size={17} /></button>
      </header>
      <div className="focus-link-fields">
        <dl className="focus-link-info">
          <dt>重点用户</dt><dd>{draft.accountName} <small>内容发布者</small></dd>
          {draft.kind === "comment" && <><dt>关联账号</dt><dd>{draft.commentName} <small>当前评论者</small></dd></>}
          {source && <><dt>来源任务</dt><dd>{source.task_title || "暂无来源任务"}</dd></>}
        </dl>
        {!source && !error && <p role="status">正在读取调查主题…</p>}
        {source && <>
          <div className="focus-link-input-label"><label htmlFor="focus-link-title">归入主题</label>
            {source.task_title && title !== source.task_title && <button className="text-link" type="button" disabled={saving}
              onClick={() => setTitle(source.task_title)}>使用任务名</button>}
          </div>
          <textarea ref={input} rows={2} id="focus-link-title" value={title} disabled={saving}
            aria-describedby="focus-link-help" placeholder="填写主题名称" onChange={(event) => setTitle(event.target.value)} />
          <p id="focus-link-help">可以改成简短的文件夹名。留空时使用完整任务名。</p>
          {folders.length > 0 && <label className="focus-link-existing">选择已有主题
            <select disabled={saving} value={folders.find((folder) => folder.title === title)?.id ?? ""} onChange={(event) => {
              const folder = folders.find((item) => item.id === event.target.value);
              if (folder) setTitle(folder.title);
            }}>
              <option value="" disabled>请选择文件夹</option>
              {folders.map((folder) => <option key={folder.id} value={folder.id}>{folder.title}</option>)}
            </select>
          </label>}
        </>}
        {error && <div className="focus-link-error" role="alert">{error}
          {!source && <button type="button" className="text-link" onClick={() => setRetry((n) => n + 1)}>重新读取</button>}
        </div>}
      </div>
      <footer className="focus-link-actions">
        <button className="btn btn-secondary compact" type="button" disabled={saving} onClick={onCancel}>取消</button>
        <button className="btn btn-primary compact" type="submit" disabled={saving || !source}>{saving ? "正在保存…" : draft.kind === "comment" ? "确认关联" : "确认加入"}</button>
      </footer>
    </form>
  </dialog>;
}

export function FocusUserNotice({ saved, onClose }: { saved: SavedFocusUser; onClose: () => void }) {
  const navigate = useNavigate();
  return <aside className="focus-link-notice" aria-label="关联结果">
    <CheckCircle2 size={19} aria-hidden="true" />
    <div role="status"><strong>{saved.kind === "comment" ? `已将「${saved.commentName}」关联到「${saved.accountName}」` : `已将发布者「${saved.accountName}」加入重点用户`}</strong>
      <p><FolderOpen size={14} aria-hidden="true" /><span title={saved.folderTitle}>{saved.folderTitle}</span></p>
    </div>
    <button type="button" className="btn btn-secondary compact" onClick={() => {
      navigate("/users", { state: { focusFolderId: saved.folderId, focusAccountId: saved.accountId,
        focusTab: saved.kind === "comment" ? "relations" : "overview" } });
    }}>查看文件夹</button>
    <button type="button" aria-label="关闭关联结果" className="focus-link-icon" onClick={onClose}><X size={15} /></button>
  </aside>;
}
