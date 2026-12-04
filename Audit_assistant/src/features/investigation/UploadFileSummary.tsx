import { useEffect, useId, useState } from "react";
import { ChevronDown, ChevronUp, Files, Film, Image } from "lucide-react";
import type { buildUploadManifestView } from "./confirmationView";

const uploadFilesPerPage = 6;

// Presentation only: the complete manifest remains owned by the draft.
export function UploadFileSummary({ upload }: { upload: ReturnType<typeof buildUploadManifestView> }) {
  const [isUploadListExpanded, setIsUploadListExpanded] = useState(false);
  const [uploadPage, setUploadPage] = useState(0);
  const uploadListId = useId();
  const uploadPageCount = Math.max(1, Math.ceil(upload.count / uploadFilesPerPage));
  const currentUploadPage = Math.min(uploadPage, uploadPageCount - 1);
  const uploadPageStart = currentUploadPage * uploadFilesPerPage;
  const uploadVideoCount = upload.files.filter(file => file.mediaType === "视频").length;

  useEffect(() => {
    setUploadPage(page => Math.min(page, uploadPageCount - 1));
  }, [uploadPageCount]);

  return (
    <section className="task-upload-files" aria-label="审核文件">
      <h4 className="task-upload-section-title">审核文件</h4>
      <div className="task-upload-summary">
        <Files className="task-upload-summary-icon" size={28} aria-hidden="true" />
        <div className="task-upload-summary-copy" aria-live="polite">
          <strong>已纳入 {upload.count} 个文件</strong>
          <span>{upload.count - uploadVideoCount} 张图片 · {uploadVideoCount} 个视频 · 全部逐一审核</span>
        </div>
        <button type="button" className="task-suggestion-text-action task-upload-toggle"
          aria-expanded={isUploadListExpanded} aria-controls={uploadListId}
          onClick={() => setIsUploadListExpanded(expanded => !expanded)}>
          {isUploadListExpanded ? "收起清单" : "查看文件清单"}
          {isUploadListExpanded ? <ChevronUp size={14} aria-hidden="true" /> : <ChevronDown size={14} aria-hidden="true" />}
        </button>
      </div>
      <div id={uploadListId} hidden={!isUploadListExpanded}>
        {upload.count ? <ol className="task-upload-file-list" aria-label="上传文件清单" start={uploadPageStart + 1}>
          {upload.files.slice(uploadPageStart, uploadPageStart + uploadFilesPerPage).map(file => (
            <li key={file.id}>
              {file.mediaType === "视频" ? <Film size={18} aria-hidden="true" /> : <Image size={18} aria-hidden="true" />}
              <span className="task-upload-filename">{file.filename}</span>
              <span className="task-upload-file-type">{file.mediaType}</span>
            </li>
          ))}
        </ol> : <p className="task-upload-empty">暂无上传文件，请在对话中添加附件。</p>}
        {upload.count > uploadFilesPerPage ? <nav className="task-upload-pagination" aria-label="上传文件分页">
          <span aria-live="polite">第 {uploadPageStart + 1}–{Math.min(uploadPageStart + uploadFilesPerPage, upload.count)} 个，共 {upload.count} 个</span>
          <div>
            <button type="button" className="task-suggestion-text-action" disabled={currentUploadPage === 0} onClick={() => setUploadPage(currentUploadPage - 1)}>上一页</button>
            <span>{currentUploadPage + 1} / {uploadPageCount}</span>
            <button type="button" className="task-suggestion-text-action" disabled={currentUploadPage === uploadPageCount - 1} onClick={() => setUploadPage(currentUploadPage + 1)}>下一页</button>
          </div>
        </nav> : null}
      </div>
    </section>
  );
}
