import { useApplicationAuth } from "../auth/AuthBoundary";
import { useCallback, useEffect, useRef, useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { AccountHeader } from "./AccountHeader";
import { AccountSidebar } from "./AccountSidebar";
import { AccountTabs, type AccountTabKey } from "./AccountTabs";
import { OverviewTab } from "./OverviewTab";
import { RelatedAccountsCard } from "./RelatedAccountsCard";
import { RiskHistoryPreviewCard } from "./RiskHistoryPreviewCard";
import { MonitoringTimeline } from "./MonitoringTimeline";
import { MonitoringPlanCard } from "./MonitoringPlanCard";
import { OutputPagination } from "../task-outputs/OutputPagination";
import { Toast } from "../../components/feedback/Toast";
import { EmptyState } from "../../components/feedback/EmptyState";
import { ErrorState } from "../../components/feedback/ErrorState";
import { LoadingState } from "../../components/feedback/LoadingState";
import { type FocusFolder, applySourceJob, buildTimeline, fetchMonitoredAccounts, fetchMonitoredFolders, fetchMonitoredRiskPage, fetchTimelineRiskResults } from "../../services/focusUsers";
import { fetchJob } from "../../services/jobs";
import type { MonitoredAccount, RiskOutput } from "../../types/focusUsers";
import type { AuditResult, RawJob } from "../../types/jobs";

interface FocusUsersPageProps {
  onInvestigate: (account: MonitoredAccount) => Promise<void>;
}

export function FocusUsersPage({ onInvestigate }: FocusUsersPageProps) {
  const { user } = useApplicationAuth();
  const [accounts, setAccounts] = useState<MonitoredAccount[]>([]);
  const { state } = useLocation();
  const targetId: string = typeof state?.focusAccountId === "string" ? state.focusAccountId : "";
  const [selectedId, setSelectedId] = useState(targetId);
  const [folders, setFolders] = useState<FocusFolder[]>([]);
  const [folderError, setFolderError] = useState("");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [toast, setToast] = useState<{ message: string; tone: "success" | "info" } | null>(null);
  const listRequest = useRef(0);
  const loadAccounts = useCallback(async () => {
    const request = ++listRequest.current;
    setLoading(true);
    setError("");
    try {
      const [accountResult, folderResult] = await Promise.allSettled([
        fetchMonitoredAccounts({ demoMode: !user }),
        fetchMonitoredFolders()
      ]);
      if (request !== listRequest.current) return;
      if (accountResult.status === "rejected") throw accountResult.reason;
      const items = accountResult.value;
      if (folderResult.status === "fulfilled") {
        setFolders(folderResult.value.items);
        setFolderError("");
      } else {
        setFolderError("调查主题读取失败，可重试或从全部账号中查找。");
      }
      setAccounts(items);
      setSelectedId((id) => items.some((item) => item.id === id) ? id : items[0]?.id ?? "");
    } catch (error) {
      if (request === listRequest.current) setError(error instanceof Error ? error.message : "重点用户数据加载失败");
    } finally {
      if (request === listRequest.current) setLoading(false);
    }
  }, [user?.id]);

  useEffect(() => {
    setAccounts([]);
    setFolders([]);
    setFolderError("");
    void loadAccounts();
    return () => { listRequest.current++; };
  }, [loadAccounts]);

  useEffect(() => {
    if (!toast) return;
    const timer = window.setTimeout(() => setToast(null), 2200);
    return () => window.clearTimeout(timer);
  }, [toast]);

  const selected = accounts.find((account) => account.id === selectedId);

  if (!accounts.length && (loading || error)) {
    return <main className="focus-users-shell">
      {loading ? <LoadingState label="正在加载真实重点用户与评论关系..." /> : <ErrorState message={error} onRetry={loadAccounts} />}
    </main>;
  }

  return (
    <main className="focus-users-shell">
      {error && <ErrorState message={error} onRetry={loadAccounts} />}
      <div className="focus-users-layout">
        <AccountSidebar accounts={accounts} folders={folders} selectedAccountId={selectedId}
          scope={user?.id || "local"} loadError={folderError} onRetry={loadAccounts} onSelectAccount={setSelectedId} />
        {selected ? (
          <AccountWorkspace key={selected.id} account={selected} onInvestigate={onInvestigate}
            initialTab={selected.id === targetId && state?.focusTab === "relations" ? "relations" : "overview"}
            listLoading={loading} onRefresh={loadAccounts}
            notify={(message, tone = "success") => setToast({ message, tone })} />
        ) : (
          <section className="loading-panel">
            <EmptyState title="暂无重点用户" description="从审核结果关联评论用户后，账号和评论关系会显示在这里。" />
          </section>
        )}
      </div>
      {toast && <Toast message={toast.message} tone={toast.tone} />}
    </main>
  );
}

type RiskPage = Awaited<ReturnType<typeof fetchMonitoredRiskPage>>;
type PageRequest = { page: number; size: number; asOf?: string };
const firstPage: PageRequest = { page: 1, size: 20 };

function AccountWorkspace({ account, initialTab, listLoading, onRefresh, notify, onInvestigate }: FocusUsersPageProps & {
  account: MonitoredAccount;
  initialTab: AccountTabKey;
  listLoading: boolean;
  onRefresh: () => void;
  notify: (message: string, tone?: "success" | "info") => void;
}) {
  const navigate = useNavigate();
  const [tab, setTab] = useState<AccountTabKey>(initialTab);
  const [summary, setSummary] = useState<RiskPage | null>(null);
  const [history, setHistory] = useState<(PageRequest & { data: RiskPage }) | null>(null);
  const [riskLoading, setRiskLoading] = useState(true);
  const [failedPage, setFailedPage] = useState<PageRequest | null>(null);
  const riskRequest = useRef(0);
  const [sourceJob, setSourceJob] = useState<RawJob>();
  const [sourceError, setSourceError] = useState(false);
  const [sourceRetry, setSourceRetry] = useState(0);
  const [timelineResults, setTimelineResults] = useState<AuditResult[]>([]);
  const [timelineError, setTimelineError] = useState(false);
  const [timelineLoading, setTimelineLoading] = useState(false);
  const [timelineRetry, setTimelineRetry] = useState(0);

  const loadRiskPage = useCallback(async (query: PageRequest) => {
    const request = ++riskRequest.current;
    setRiskLoading(true);
    setFailedPage(null);
    try {
      const data = await fetchMonitoredRiskPage(account, (query.page - 1) * query.size, query.size, query.asOf);
      if (request !== riskRequest.current) return;
      if (query.page === 1) setSummary(data);
      setHistory({ ...query, data });
    } catch {
      if (request === riskRequest.current) setFailedPage(query);
    } finally {
      if (request === riskRequest.current) setRiskLoading(false);
    }
  }, [account]);

  useEffect(() => {
    void loadRiskPage(firstPage);
    return () => { riskRequest.current++; };
  }, [loadRiskPage]);

  useEffect(() => {
    let current = true;
    setSourceError(false);
    if (account.sourceJobId && !account.isDemo) {
      void fetchJob(account.sourceJobId).then((job) => { if (current) setSourceJob(job); })
        .catch(() => { if (current) setSourceError(true); });
    }
    return () => { current = false; };
  }, [account, sourceRetry]);

  useEffect(() => {
    if (tab !== "timeline" || account.isDemo) return;
    let current = true;
    setTimelineLoading(true);
    setTimelineError(false);
    void fetchTimelineRiskResults(account).then((results) => { if (current) setTimelineResults(results); })
      .catch(() => { if (current) setTimelineError(true); })
      .finally(() => { if (current) setTimelineLoading(false); });
    return () => { current = false; };
  }, [account, tab, timelineRetry]);

  const job = sourceJob?.id === account.sourceJobId ? sourceJob : undefined;
  const detail = job ? applySourceJob(account, job) : account;
  const view = summary ? {
    ...detail, metrics: { ...detail.metrics, ...summary.metrics }, latestRisk: summary.latestRisk, riskOutputs: summary.items
  } : detail;
  const refreshBusy = listLoading || riskLoading;
  const showRiskStatus = tab === "overview" || tab === "risks";
  const openRisk = (risk: RiskOutput) => {
    if (!risk.jobId || !risk.id) return notify("该产出缺少来源任务信息", "info");
    navigate(`/tasks/${encodeURIComponent(risk.jobId)}/outputs/${encodeURIComponent(risk.id)}`);
  };
  const openTask = (id: string) => {
    if (!id) return notify("该关联账号尚未创建分析任务", "info");
    navigate(`/tasks/${encodeURIComponent(id)}/outputs`);
  };

  return (
    <section className="account-workspace" aria-label="账号详情工作区">
      <AccountHeader account={view} riskReady={!!summary} isRefetching={refreshBusy} onRefetch={onRefresh}
        onCopyId={(ok) => notify(ok ? "抖音号已复制" : "抖音号复制失败，请手动复制", ok ? "success" : "info")}
        onInvestigate={onInvestigate} />
      <AccountTabs activeTab={tab} onChange={setTab} />
      {showRiskStatus && riskLoading && <LoadingState label="正在加载风险产出..." />}
      {showRiskStatus && failedPage && (tab === "risks" || failedPage.page === 1) && (
        <ErrorState message={failedPage.page > 1 ? "历史产出分页读取失败，请重试" :
          summary ? "风险产出刷新失败，已保留上次结果" : "风险产出读取失败，请重试"}
          onRetry={() => void loadRiskPage(failedPage)} />
      )}
      {(tab === "timeline" || tab === "plan") && sourceError && (
        <ErrorState message="来源任务详情读取失败，请重试" onRetry={() => setSourceRetry((value) => value + 1)} />
      )}
      {tab === "overview" ? (
        <OverviewTab account={view} riskReady={!!summary} historyCount={summary?.total} isRefetching={refreshBusy}
          onRefetch={onRefresh} onSwitchTab={setTab} onOpenDetail={openRisk} onOpenAnalysisTask={openTask} />
      ) : tab === "relations" ? (
        <RelatedAccountsCard accounts={account.relatedAccounts} variant="full" onOpenAnalysisTask={openTask} />
      ) : tab === "risks" ? history && (
        <>
          <RiskHistoryPreviewCard risks={history.data.items} totalCount={history.data.total} variant="full" onOpenRisk={openRisk} />
          {history.data.total > 0 && <OutputPagination total={history.data.total} page={history.page} pageSize={history.size}
            onPageChange={(page) => void loadRiskPage({ page, size: history.size, asOf: history.data.asOf })}
            onPageSizeChange={(size) => void loadRiskPage({ page: 1, size, asOf: history.data.asOf })} />}
        </>
      ) : tab === "timeline" ? (
        timelineLoading ? <LoadingState label="正在加载监控时间线..." /> :
        timelineError ? <ErrorState message="时间线读取失败，请重试" onRetry={() => setTimelineRetry((value) => value + 1)} /> :
        <MonitoringTimeline events={account.isDemo ? account.timeline : buildTimeline(job, timelineResults, account.relatedAccounts)} />
      ) : account.sourceJobId && !account.isDemo && !job ? (
        !sourceError && <LoadingState label="正在加载来源任务详情..." />
      ) : (
        <MonitoringPlanCard plan={view.monitoringPlan} variant="full" />
      )}
    </section>
  );
}
