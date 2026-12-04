import React from 'react';
import { createRoot } from 'react-dom/client';
import { TaskConfigCard } from '../src/features/investigation/TaskConfigCard';
import type { TaskDraft } from '../src/types/investigation';
export function mountUploadedConfig(host: HTMLElement, draft: TaskDraft) {
  createRoot(host).render(<TaskConfigCard draft={draft} onUpdateKeywords={() => {}} onUpdatePlatforms={() => {}} onStartExecution={() => {}} />);
}
