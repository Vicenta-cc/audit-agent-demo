import type { AuditComment } from "../src/types/jobs";
import type { MonitoredAccount, RelatedAccount } from "../src/types/focusUsers";

const seedFolders = [
  { id: "summer", title: "暑期旅游投诉", region: "杭州", members: ["demo-01", "demo-02", "demo-03"] },
  { id: "scenic", title: "景区宣传核查", region: "宁波", members: ["demo-01", "demo-04"] },
  { id: "live", title: "直播消费纠纷", region: "", members: ["demo-05"] },
  { id: "unknown", title: "来源待确认", region: "", members: ["demo-06"] }
];

const jobs: Record<string, string> = {
  "demo-job-scenic": "核查杭州及宁波周边景区暑期双人票与亲子套票在直播推广、团购详情和预约页面中的入园时段、加价项目及退订条件是否一致",
  "demo-job-summer": "暑期旅游投诉",
  "demo-job-live": "直播消费纠纷"
};
export const previewJobTitle = (id: string): string | undefined => jobs[id];

export const linkSource = {
  jobId: "demo-job-scenic", resultId: 61001, accountId: "demo-01", accountName: "小满游记",
  comments: [
    { comment_id: "preview-ticket-time", nickname: "溪桥散步", user_unique_id: "DEMO2001",
      content: "我选的是上午场，到预约那一步才看到这张票只能下午用。", ip_location: "浙江",
      created_at: "2026-11-25T09:15:00+08:00", audit_status: "completed", risk_score: 60, risk_level: "medium" },
    { comment_id: "preview-ticket-refund", nickname: "阿禾看展", user_unique_id: "DEMO2002",
      content: "想改周末场次，客服发来的退改说明和下单时看到的不同。", ip_location: "上海",
      created_at: "2026-11-25T09:48:00+08:00", audit_status: "completed", risk_score: 45, risk_level: "review" }
  ] satisfies AuditComment[]
};

const storageKey = "focus-preview:comment-folder-links:v1";
interface SavedLink {
  folderId: string;
  title: string;
  jobId: string;
  resultId: number;
  commentId: string;
  updatedAt: string;
}

function storedLinks(): SavedLink[] {
  let parsed: unknown;
  try { parsed = JSON.parse(localStorage.getItem(storageKey) ?? "[]"); }
  catch { return []; }
  if (!Array.isArray(parsed)) return [];
  return parsed.filter((row): row is SavedLink => row?.jobId === linkSource.jobId && row.resultId === linkSource.resultId &&
    typeof row.folderId === "string" && typeof row.title === "string" && typeof row.updatedAt === "string" &&
    linkSource.comments.some(comment => comment.comment_id === row.commentId));
}

function foldersFromLinks(links: SavedLink[]) {
  const folders = seedFolders.map(folder => ({ ...folder, members: [...folder.members] }));
  for (const link of links) {
    const folder = folders.find(item => item.id === link.folderId);
    if (!folder) folders.push({ id: link.folderId, title: link.title, region: "", members: [linkSource.accountId] });
    else if (!folder.members.includes(linkSource.accountId)) folder.members.push(linkSource.accountId);
  }
  return folders;
}

export function getFocusFolders() {
  return foldersFromLinks(storedLinks());
}

export function getLinkDraft(context: Record<string, unknown>) {
  const comment = linkSource.comments.find(item => item.comment_id === context.source_comment_id);
  if (context.source !== "comment_user_analysis" || context.source_job_id !== linkSource.jobId ||
      Number(context.parent_audit_result_id) !== linkSource.resultId || !comment) {
    throw new Error("找不到这条评论所属的示例任务");
  }
  const taskTitle = jobs[linkSource.jobId];
  const previous = storedLinks().filter(link => link.jobId === linkSource.jobId).pop();
  return {
    jobId: linkSource.jobId, taskTitle, accountId: linkSource.accountId, accountName: linkSource.accountName,
    commentId: comment.comment_id, commentName: comment.nickname, defaultTitle: previous?.title ?? taskTitle
  };
}

export function savePreviewLink(draft: ReturnType<typeof getLinkDraft>, name: string) {
  if (draft.jobId !== linkSource.jobId || draft.accountId !== linkSource.accountId ||
      !linkSource.comments.some(comment => comment.comment_id === draft.commentId)) {
    throw new Error("找不到可关联的示例评论");
  }
  const links = storedLinks();
  const title = name.trim() || jobs[draft.jobId];
  if (title === seedFolders.find(folder => folder.id === "unknown")?.title) {
    throw new Error("「来源待确认」用于尚未归组的账号，请换一个主题名");
  }
  const existing = foldersFromLinks(links).find(folder => folder.title === title);
  const id = existing?.id ?? "topic-" + crypto.randomUUID();
  const other = links.filter(link => link.folderId !== id || link.commentId !== draft.commentId);
  const record: SavedLink = { folderId: id, title, jobId: draft.jobId, resultId: linkSource.resultId,
    commentId: draft.commentId, updatedAt: new Date().toISOString() };
  try { localStorage.setItem(storageKey, JSON.stringify([...other, record])); }
  catch { throw new Error("无法保存到此浏览器，请检查本地存储权限后重试"); }
  return { id, title };
}

export function accountsWithPreviewLinks(accounts: MonitoredAccount[]): MonitoredAccount[] {
  const links = storedLinks();
  return accounts.map(account => {
    if (account.id !== linkSource.accountId || !links.length) return account;
    const relations = new Map<string, RelatedAccount>();
    for (const link of links) {
      const comment = linkSource.comments.find(item => item.comment_id === link.commentId)!;
      const id = "linked-" + comment.user_unique_id;
      relations.set(id, { id, name: comment.nickname, platform: account.platform, publicDouyinId: comment.user_unique_id,
        secUid: "", profileUrl: "", sourceCommentId: comment.comment_id, sourceCommentText: comment.content,
        sourceRiskContent: account.riskOutputs.find(item => item.id === String(link.resultId))?.title ?? "",
        sourceAuditResultId: link.resultId, analysisJobId: "", analysisJobName: "", analysisStatus: "linked",
        updatedAt: link.updatedAt, updatedAtLabel: new Date(link.updatedAt).toLocaleString("zh-CN") });
    }
    const relatedAccounts = [...relations.values()].reverse().concat(account.relatedAccounts);
    return { ...account, relatedAccounts, metrics: { ...account.metrics, relatedAccountCount: relatedAccounts.length } };
  });
}
