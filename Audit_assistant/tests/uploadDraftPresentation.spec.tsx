import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { expect, test } from '@playwright/test';
import { buildConfirmationCardView } from '../src/features/investigation/confirmationView';
import { TaskConfirmationCard } from '../src/features/investigation/TaskConfirmationCard';
import { InvestigationContextDrawer } from '../src/features/investigation/InvestigationContextDrawer';
import { restoreInvestigationWorkspace } from '../src/features/investigation/workspaceRecovery';
import type { TaskDraft } from '../src/types/investigation';
import type { ConfirmationPreview, InvestigationDraftArtifact, InvestigationWorkspaceState, UploadManifest } from '../src/types/investigationCreation';
const manifest = (prefix: string, count = 31): UploadManifest => ({ schema_version: 'upload-manifest-v1', session_id: 'workspace', assets: Array.from({ length: count }, (_, index) => ({ id: `${prefix}-${index}`, filename: `${prefix}-${index}.${index % 2 ? 'mp4' : 'png'}`, media_type: index % 2 ? 'video' : 'image', content_type: index % 2 ? 'video/mp4' : 'image/png', size: 200, sha256: 'a'.repeat(64) })) });
const upload = manifest('current');
const draft: TaskDraft = { taskName: '素材审核', taskType: '上传素材审核', subject: '识别违规宣传', mode: 'upload', platforms: [], keywords: [], matchedRuleSet: '审核规则', ruleSetDescription: '', status: '等待确认', confirmed: false, uploadManifest: upload };
const preview: ConfirmationPreview = { draft_id: 'draft', draft_revision: 2, title: draft.taskName, objective: draft.subject, mode: 'upload', platform: 'local', upload_manifest: upload, resolved_search_terms: [], creator_url: '', recall_plan: { strategy: 'none', lexicon_id: '', lexicon_title: '', enabled_main_term_count: 0, enabled_main_terms: [], temporary_terms: [], source_lexicon_ids: [] }, ruleset_revision: { id: 'rule-v1', ruleset_id: 'rule', name: '审核规则', domain: 'risk', version: 1, enabled_rule_count: 1, content_hash: 'hash' }, max_notes: 10, max_posts_per_keyword: 30, max_comments_per_post: 20, can_confirm: true, blockers: [] };
const artifact = (files: UploadManifest, revision: number): InvestigationDraftArtifact => ({ artifact_type: 'investigation_draft', presentation_stage: 'confirmation', draft_id: 'draft', draft_revision: revision, draft: { id: 'draft', current_revision: revision, status: 'DRAFT', title: draft.taskName, objective: draft.subject, created_at: '', updated_at: '', confirmed_revision: null, confirmed_at: '', configuration: { schema_version: 'investigation-draft-config-v4', platform: 'local', investigation: { mode: 'upload', upload_manifest: files }, judgement: { strategy: 'existing_ruleset', ruleset_revision_id: 'rule-v1', expected_ruleset_version: 1, expected_ruleset_content_hash: 'hash' } } }, confirmation_preview: { ...preview, draft_revision: revision, upload_manifest: files }, suggestion: null });

test('upload confirmation displays all 31 ordered files, objective, rules, and keeps confirmation gate', () => {
  const view = buildConfirmationCardView(draft, preview);
  expect(view.upload?.count).toBe(31);
  expect(view.upload?.files.map(file => file.id)).toEqual(upload.assets.map(file => file.id));
  const markup = renderToStaticMarkup(<TaskConfirmationCard draft={draft} preview={preview} onOpenConfig={() => {}} onStartExecution={() => {}} />);
  for (const label of ['current-30.png', 'current-1.mp4', '审核规则', '识别违规宣传']) expect(markup).toContain(label);
  for (const label of ['采集平台', '最终搜索词', '创作者主页', '采集数量', '每帖最多', '统一采集与分析设置']) expect(markup).not.toContain(label);
  expect(buildConfirmationCardView(draft, { ...preview, can_confirm: false }).canConfirm).toBe(false);
  expect(buildConfirmationCardView(draft, { ...preview, blockers: [{ code: 'RULE_REQUIRED', message: '请选择规则', resource_id: '', resource_type: '', latest_safe_summary: {}, management_url: '' }] }).canConfirm).toBe(false);
});
test('historical drawer uses its own manifest rather than current preview', () => {
  const markup = renderToStaticMarkup(<InvestigationContextDrawer isOpen type="task_config" onClose={() => {}} draft={{ ...draft, uploadManifest: manifest('historic', 2), confirmed: true }} confirmationPreview={preview} />);
  expect(markup).toContain('historic-0.png'); expect(markup).toContain('historic-1.mp4');
  for (const label of ['current-', '本次搜索词', '采集范围']) expect(markup).not.toContain(label);
});
test('recovery retains all sent attachments and independent manifests for the same draft revisions', () => {
  const older = artifact(manifest('older', 2), 1), newer = artifact(upload, 2);
  const attachment = { ...upload.assets[0], status: 'ready', session_id: 'workspace', created_at: '', updated_at: '', content_url: '/api/files/1' };
  const state = { workspace: { workspace_session_id: 'workspace', status: 'active', created_at: '', updated_at: '' }, draft_artifact: newer, run: null, messages: [
    { message_id: 'user-1', turn_id: 'one', role: 'user', content: '', attachments: [attachment], sequence: 1, created_at: '' },
    { message_id: 'old', turn_id: 'one', role: 'assistant', content: '', artifact: older, sequence: 2, created_at: '' },
    { message_id: 'user-2', turn_id: 'two', role: 'user', content: '加一个', attachments: [{ ...attachment, id: 'second' }], sequence: 3, created_at: '' },
    { message_id: 'new', turn_id: 'two', role: 'assistant', content: '', artifact: newer, sequence: 4, created_at: '' }
  ] } as InvestigationWorkspaceState;
  const restored = restoreInvestigationWorkspace(state);
  expect(restored.messages.find(message => message.id === 'user-1')?.attachments).toEqual([attachment]);
  expect(restored.messages.find(message => message.id === 'user-2')?.attachments?.[0].id).toBe('second');
  expect(restored.messages.find(message => message.id === 'old')?.draftData?.uploadManifest).toEqual(older.confirmation_preview.upload_manifest);
  expect(restored.messages.find(message => message.id === 'new')?.confirmationPreview?.upload_manifest).toEqual(upload);
  expect(restored.draft.uploadManifest).toEqual(upload); expect(restored.draft.platforms).toEqual([]);
});
test('existing search and detail confirmation fields remain intact', () => {
  const search = buildConfirmationCardView({ ...draft, mode: 'search', platforms: ['xhs'] }, { ...preview, mode: 'search', platform: 'xhs', resolved_search_terms: ['主题'] });
  expect(search.platform).toBe('小红书'); expect(search.termsOrCreator).toBe('主题'); expect(search.upload).toBeNull();
  expect(buildConfirmationCardView({ ...draft, mode: 'detail', postUrl: 'https://example.test/post' }).termsOrCreator).toBe('https://example.test/post');
});

test('upload suggestion generates configuration without platform selection and keeps readonly gate', async () => {
  const { TaskSuggestionCard } = await import('../src/features/investigation/TaskSuggestionCard');
  const props = { assistantContent: '上传素材', literalAssistantContent: true, shouldStream: false, showSuggestionCard: true, onStreamingComplete() {}, draft, preview, isReadOnly: false, onUpdatePlatforms() {}, onGenerateConfig() {}, onOpenAnalysisPlan() {} };
  const markup = renderToStaticMarkup(<TaskSuggestionCard {...props} />);
  for (const label of ['待核对文件', 'current-30.png', '识别违规宣传', '审核规则']) expect(markup).toContain(label);
  for (const label of ['待选择平台', '本次实际搜索词', '采集平台单选']) expect(markup).not.toContain(label);
  expect(markup).toMatch(/<button[^>]*class="mt-button mt-button-primary"[^>]*>生成任务配置/);
  expect(markup).not.toMatch(/<button[^>]*disabled[^>]*>生成任务配置/);
  expect(renderToStaticMarkup(<TaskSuggestionCard {...props} isReadOnly />)).toMatch(/<button[^>]*disabled[^>]*>生成任务配置/);
});

test('confirmed upload summary preserves full file count and uploaded source', async ({ page }) => {
  await page.route('**/api/auth/config', route => route.fulfill({ json: { enabled: false } }));
  await page.goto('/');
  await page.evaluate(async draft => {
    const load = (path: string) => import(path);
    const { mountUploadedConfig } = await load('/tests/uploadDraftPresentationMount.tsx');
    const host = document.createElement('div'); document.body.replaceChildren(host);
    mountUploadedConfig(host, draft);
  }, { ...draft, confirmed: true });
  const summary = page.getByLabel('任务配置轻量摘要');
  await expect(summary).toContainText('上传文件'); await expect(summary).toContainText('31 个文件');
  await expect(summary).not.toContainText('全平台'); await expect(summary).not.toContainText('召回词');
  await page.getByRole('button', { name: '查看配置' }).click();
  await expect(page.getByLabel('研判任务确认卡')).toContainText('current-30.png');
  await expect(page.getByLabel('研判任务确认卡')).not.toContainText('临时召回词');
});

test('historical upload confirmation cannot start current draft', () => {
  const markup = renderToStaticMarkup(<TaskConfirmationCard draft={draft} preview={preview} isReadOnly onOpenConfig={() => {}} onStartExecution={() => {}} />);
  expect(markup).toMatch(/<button[^>]*disabled[^>]*>[\s\S]*确认并开始调查/);
});
