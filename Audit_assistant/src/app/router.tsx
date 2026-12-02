import { Navigate, Route, Routes, useParams } from "react-router-dom";
import { AdminUsersPage } from "../features/auth/AdminUsersPage";
import { MonitorTasksPage } from "../features/monitor-tasks/MonitorTasksPage";
import { AnalysisRecordsPage } from "../features/investigation/AnalysisRecordsPage";
import { InvestigationEvidenceAppendixPage } from "../features/investigation/InvestigationEvidenceAppendixPage";
import { InvestigationPage } from "../features/investigation/InvestigationPage";
import { InvestigationReportPage } from "../features/investigation/InvestigationReportPage";
import { RiskWorkbenchPage } from "../features/risk-workbench/RiskWorkbenchPage";
import { RuleCandidatePreviewPage } from "../features/rule-assistant/RuleCandidatePreviewPage";
import { LexiconCandidatePreviewPage } from "../features/rule-assistant/LexiconCandidatePreviewPage";
import { TaskOutputDetailPage } from "../features/task-outputs/TaskOutputDetailPage";
import { TaskOutputsPage } from "../features/task-outputs/TaskOutputsPage";

function RuleStructureRedirect() {
  const { ruleSetId } = useParams();
  const search = new URLSearchParams({ view: "audit-rules", ruleSetId: ruleSetId! });
  return <Navigate to={`/investigation?${search}`} replace />;
}

export function AppRouter() {
  return (
    <Routes>
      <Route path="/admin/users" element={<AdminUsersPage />} />
      <Route path="/" element={<Navigate to="/investigation" replace />} />
      <Route path="/investigation/:investigationId/report" element={<InvestigationReportPage />} />
      <Route path="/investigation/:investigationId/report/evidence" element={<InvestigationEvidenceAppendixPage />} />
      <Route path="/investigation/:investigationId/analysis-records" element={<AnalysisRecordsPage />} />
      <Route path="/knowledge-center" element={<Navigate to="/investigation?view=audit-rules" replace />} />
      <Route path="/rule-assistant/rulesets" element={<Navigate to="/investigation?view=audit-rules" replace />} />
      <Route path="/rule-assistant/lexicons" element={<Navigate to="/investigation?view=slang-library" replace />} />
      <Route path="/rule-assistant/structure/:ruleSetId" element={<RuleStructureRedirect />} />
      <Route path="/rule-assistant/import-preview/:previewId" element={<RuleCandidatePreviewPage />} />
      <Route path="/rule-assistant/lexicon-preview/:conversationId" element={<LexiconCandidatePreviewPage />} />
      <Route element={<InvestigationPage />}>
        <Route path="/investigation" element={null} />
        <Route path="/investigation/:investigationId" element={null} />
        <Route path="/users" element={null} />
        <Route path="/crawler-accounts" element={null} />
        <Route path="/tasks" element={<MonitorTasksPage />} />
        <Route path="/tasks/new" element={<Navigate to="/investigation" replace />} />
        <Route path="/tasks/chat-new" element={<Navigate to="/investigation" replace />} />
        <Route path="/tasks/chat" element={<Navigate to="/investigation" replace />} />
        <Route path="/tasks/:taskId/outputs" element={<TaskOutputsPage />} />
        <Route path="/tasks/:taskId/outputs/:outputId" element={<TaskOutputDetailPage />} />
        <Route path="/risk" element={<RiskWorkbenchPage />} />
      </Route>
      <Route path="*" element={<Navigate to="/investigation" replace />} />
    </Routes>
  );
}
