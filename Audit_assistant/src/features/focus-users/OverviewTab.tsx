import type { OpenProfileInvestigation } from "../../services/investigationCreation";
import type { AccountTabKey } from "./AccountTabs";
import { LatestRiskCard } from "./LatestRiskCard";
import { RelatedAccountsCard } from "./RelatedAccountsCard";
import { RiskHistoryPreviewCard } from "./RiskHistoryPreviewCard";
import type { MonitoredAccount, RiskOutput } from "../../types/focusUsers";

interface OverviewTabProps {
  account: MonitoredAccount;
  riskReady: boolean;
  historyCount?: number;
  isRefetching: boolean;
  onRefetch: () => void;
  onSwitchTab: (tab: AccountTabKey) => void;
  onOpenDetail: (risk: RiskOutput) => void;
  onInvestigate: OpenProfileInvestigation;
}

export function OverviewTab({
  account,
  riskReady,
  historyCount,
  isRefetching,
  onRefetch,
  onSwitchTab,
  onOpenDetail,
  onInvestigate
}: OverviewTabProps) {
  return (
    <div className="overview-tab-wrapper">
      {riskReady && <LatestRiskCard
        risk={account.latestRisk}
        isRefetching={isRefetching}
        onRefetch={onRefetch}
        onViewHistory={() => onSwitchTab("risks")}
        onOpenDetail={onOpenDetail}
      />}

      <div className="overview-two-col">
        {riskReady && <RiskHistoryPreviewCard
          risks={account.riskOutputs}
          totalCount={historyCount}
          onViewAll={() => onSwitchTab("risks")}
          onOpenRisk={onOpenDetail}
        />}

        <RelatedAccountsCard
          accounts={account.relatedAccounts.slice(0, 2)}
          totalCount={account.relatedAccounts.length}
          variant="preview"
          onViewAll={() => onSwitchTab("relations")}
          onInvestigate={onInvestigate}
        />
      </div>
    </div>
  );
}
