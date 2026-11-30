import { useRef, useState } from "react";
import {
  ClipboardCopy,
  Clock3,
  ExternalLink,
  Loader2,
  UserSearch,
  RefreshCw,
  UsersRound,
  AlertTriangle
} from "lucide-react";
import { PlatformIcon } from "../../components/common/PlatformIcon";
import type { MonitoredAccount } from "../../types/focusUsers";
import { AccountAvatar } from "./AccountAvatar";

interface AccountHeaderProps {
  account: MonitoredAccount;
  riskReady: boolean;
  isRefetching: boolean;
  onCopyId: (succeeded: boolean) => void;
  onRefetch: () => void;
  onInvestigate: (account: MonitoredAccount) => Promise<void>;
}

export function AccountHeader({
  account,
  riskReady,
  isRefetching,
  onCopyId,
  onRefetch,
  onInvestigate
}: AccountHeaderProps) {
  const [opening, setOpening] = useState(false);
  const [openError, setOpenError] = useState("");
  const openingRef = useRef(false);
  const isDouyin = account.platform === "抖音";
  const profileUrl = isDouyin ? account.profileUrl : "";

  const handleCopy = async () => {
    if (!account.publicDouyinId || !navigator.clipboard?.writeText) {
      onCopyId(false);
      return;
    }
    try {
      await navigator.clipboard.writeText(account.publicDouyinId);
      onCopyId(true);
    } catch {
      onCopyId(false);
    }
  };

  const startInvestigation = async () => {
    if (openingRef.current) return;
    if (!profileUrl) {
      setOpenError(isDouyin ? "当前账号缺少可用的抖音主页链接，无法发起调查。" : "当前仅支持从抖音账号主页发起调查。");
      return;
    }
    openingRef.current = true;
    setOpening(true);
    setOpenError("");
    try {
      await onInvestigate(account);
    } catch (error) {
      setOpenError(error instanceof Error && error.message ? error.message : "新调查创建失败，请重试。");
    } finally {
      openingRef.current = false;
      setOpening(false);
    }
  };

  return (
    <section className="account-header-card">
      <div className="account-header-toolbar">
        <div className="account-header-info">
          <AccountAvatar name={account.name} src={account.avatarUrl} variant="detail" />
          <div className="account-header-titles">
            <div className="account-name-row">
              <h2>
                {profileUrl ? (
                  <a className="account-profile-link" href={profileUrl} target="_blank" rel="noopener noreferrer">
                    {account.name}
                    <ExternalLink size={14} aria-hidden="true" />
                  </a>
                ) : account.name}
              </h2>
              <PlatformIcon platform={account.platform} size={15} />
              {isDouyin ? <div className="account-id-row">
                {profileUrl ? (
                  <a href={profileUrl} target="_blank" rel="noopener noreferrer">
                    抖音号：{account.publicDouyinId || "未提供"}
                  </a>
                ) : <span>抖音号：{account.publicDouyinId || "未提供"}</span>}
                {account.publicDouyinId ? (
                  <button className="copy-button" type="button" onClick={handleCopy} title="复制抖音号" aria-label="复制抖音号">
                    <ClipboardCopy size={13} />
                  </button>
                ) : null}
              </div> : null}
            </div>
          </div>
        </div>

        <div className="account-header-actions">
          <button
            className="mt-button mt-button-secondary mt-button-small btn-compressed"
            type="button"
            onClick={onRefetch}
            disabled={isRefetching}
          >
            {isRefetching ? <Loader2 className="spin" size={14} /> : <RefreshCw size={14} />}
            <span>刷新数据</span>
          </button>

          <button
            className="mt-button mt-button-primary mt-button-small btn-compressed"
            type="button"
            onClick={startInvestigation}
            disabled={opening}
            aria-busy={opening}
          >
            {opening ? <Loader2 className="spin" size={15} /> : <UserSearch size={15} />}
            <span>{opening ? "正在创建调查…" : "调查该重点用户"}</span>
          </button>
        </div>
      </div>
      {openError && <p role="alert" className="card-heading-helper">{openError}</p>}

      <div className="account-summary-metrics">
        <div className="acc-metric-item">
          <AlertTriangle size={15} style={{ color: "var(--color-warning)" }} />
          <span className="acc-metric-label">近期风险产出：</span>
          <strong className="acc-metric-val">{riskReady ? `${account.metrics.recentRiskCount} 条` : "—"}</strong>
          <span className="acc-metric-sub">({account.metrics.riskRangeLabel})</span>
        </div>

        <div className="acc-metric-item">
          <UsersRound size={15} style={{ color: "var(--color-primary)" }} />
          <span className="acc-metric-label">疑似关联账号：</span>
          <strong className="acc-metric-val">{account.metrics.relatedAccountCount} 个</strong>
        </div>

        <div className="acc-metric-item">
          <Clock3 size={15} style={{ color: "#64748b" }} />
          <span className="acc-metric-label">最近同步：</span>
          <strong className="acc-metric-val">{account.metrics.lastSyncTime}</strong>
          <span className="acc-metric-sub">({account.metrics.lastSyncAgo})</span>
        </div>
      </div>

    </section>
  );
}
