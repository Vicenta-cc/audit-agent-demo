import React from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { TaskConfigCard } from '../src/features/investigation/TaskConfigCard';
import { TaskSuggestionCard } from '../src/features/investigation/TaskSuggestionCard';
import { TaskConfirmationCard } from '../src/features/investigation/TaskConfirmationCard';
import type { TaskDraft } from '../src/types/investigation';
import type { ConfirmationPreview } from '../src/types/investigationCreation';
import '../src/styles/tokens.css';
import '../src/styles/investigation-workspace.css';
export function mountUploadedConfig(host: HTMLElement, draft: TaskDraft) {
  createRoot(host).render(<TaskConfigCard draft={draft} onUpdateKeywords={() => {}} onUpdatePlatforms={() => {}} onStartExecution={() => {}} />);
}

interface SuggestionEntry {
  label: string;
  draft: TaskDraft;
  preview: ConfirmationPreview;
  isReadOnly?: boolean;
}

let suggestionRoot: Root;
let suggestionHost: HTMLElement;

export function updateUploadedSuggestions(entries: SuggestionEntry[]) {
  const recordAction = (action: string) => {
    suggestionHost.dataset[action] = String(Number(suggestionHost.dataset[action] || 0) + 1);
  };
  suggestionRoot.render(<>{entries.map(entry => (
    <section key={entry.label} aria-label={entry.label}>
      <TaskSuggestionCard
        assistantContent="上传素材"
        literalAssistantContent
        shouldStream={false}
        showSuggestionCard
        onStreamingComplete={() => {}}
        draft={entry.draft}
        preview={entry.preview}
        isReadOnly={entry.isReadOnly || false}
        onUpdatePlatforms={() => recordAction('platformChanges')}
        onGenerateConfig={() => recordAction('generated')}
        onOpenAnalysisPlan={() => recordAction('rulesOpened')}
      />
    </section>
  ))}</>);
}

export function mountUploadedSuggestions(host: HTMLElement, entries: SuggestionEntry[]) {
  suggestionHost = host;
  suggestionRoot = createRoot(host);
  updateUploadedSuggestions(entries);
}

interface ConfirmationEntry extends SuggestionEntry {
  isConfirming?: boolean;
}

export function mountUploadedConfirmations(host: HTMLElement, entries: ConfirmationEntry[]) {
  const recordAction = (action: string) => {
    host.dataset[action] = String(Number(host.dataset[action] || 0) + 1);
  };
  createRoot(host).render(<>{entries.map(entry => (
    <section key={entry.label} aria-label={entry.label}>
      <TaskConfirmationCard
        draft={entry.draft}
        preview={entry.preview}
        isReadOnly={entry.isReadOnly}
        isConfirming={entry.isConfirming}
        onOpenConfig={() => recordAction('configOpened')}
        onStartExecution={() => recordAction('started')}
      />
    </section>
  ))}</>);
}
