import type { ReactNode } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter } from "react-router-dom";

// Import through Vite's normal module graph so router context is shared with
// the production components (direct prebundle URLs can create a second copy).
export function mountPresentation(host: HTMLElement, content: ReactNode) {
  createRoot(host).render(<MemoryRouter>{content}</MemoryRouter>);
}

// Exercise production workspace routing with a real router in browser tests.
export async function mountInvestigationWorkspace(host: HTMLElement, sessionId: string) {
  const { Routes, Route } = await import('react-router-dom');
  const { InvestigationPage } = await import('../src/features/investigation/InvestigationPage');
  createRoot(host).render(<MemoryRouter initialEntries={[`/investigation/${encodeURIComponent(sessionId)}`]}>
    <Routes><Route path="/investigation/:investigationId" element={<InvestigationPage />} /></Routes>
  </MemoryRouter>);
}

export async function mountSinglePostCards(host: HTMLElement, draft: import('../src/types/investigation').TaskDraft,
  preview: import('../src/types/investigationCreation').ConfirmationPreview,
  detail: import('../src/types/reports').ReportPostDetail) {
  const { TaskSuggestionCard } = await import('../src/features/investigation/TaskSuggestionCard');
  const { TaskConfirmationCard } = await import('../src/features/investigation/TaskConfirmationCard');
  const { TaskConfigCard } = await import('../src/features/investigation/TaskConfigCard');
  const { ReportPostSourceDetails } = await import('../src/features/investigation/ReportPostSourceDetails');
  mountPresentation(host, <main style={{ maxWidth: 760, margin: '0 auto', padding: 16 }}>
    <TaskSuggestionCard draft={draft} preview={preview} assistantContent="已保留本次目标作品。"
      shouldStream={false} showSuggestionCard onStreamingComplete={() => {}} isReadOnly={false}
      onUpdatePlatforms={() => {}} onGenerateConfig={() => {}} onOpenAnalysisPlan={() => {}}
      onOpenKeywordEditor={() => {}} />
    <TaskConfirmationCard draft={draft} preview={preview} onOpenConfig={() => {}}
      onStartExecution={() => {}} onOpenKeywordEditor={() => {}} />
    <TaskConfigCard draft={{ ...draft, confirmed: true, status: '已创建' }}
      onUpdateKeywords={() => {}} onUpdatePlatforms={() => {}} onStartExecution={() => {}} />
    <ReportPostSourceDetails detail={detail} reportVersionId="single-post-report" />
  </main>);
}

export async function mountSinglePostParameters(host: HTMLElement, preview: import('../src/types/investigationCreation').ConfirmationPreview) {
  const { TaskParametersForm } = await import('../src/features/investigation/TaskParametersForm');
  mountPresentation(host, <TaskParametersForm preview={preview} commentLimit={100} onSave={async () => { throw new Error('readonly'); }} onDirty={() => {}} />);
}
