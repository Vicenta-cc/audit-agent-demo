import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { expect, test, type Page } from '@playwright/test';
import { buildConfirmationCardView } from '../src/features/investigation/confirmationView';
import { TaskConfirmationCard } from '../src/features/investigation/TaskConfirmationCard';
import { InvestigationContextDrawer } from '../src/features/investigation/InvestigationContextDrawer';
import { restoreInvestigationWorkspace } from '../src/features/investigation/workspaceRecovery';
import type { TaskDraft } from '../src/types/investigation';
import type { ConfirmationPreview, InvestigationDraftArtifact, InvestigationWorkspaceState, UploadManifest } from '../src/types/investigationCreation';
const manifest = (prefix: string, count = 31): UploadManifest => ({ session_id: 'workspace', assets: Array.from({ length: count }, (_, index) => ({ id: `${prefix}-${index}`, filename: `${prefix}-${index}.${index % 2 ? 'mp4' : 'png'}`, media_type: index % 2 ? 'video' : 'image', content_type: index % 2 ? 'video/mp4' : 'image/png', size: 200, sha256: 'a'.repeat(64) })) });
const upload = manifest('current');
const draft: TaskDraft = { taskName: '素材审核', taskType: '上传素材审核', subject: '识别违规宣传', mode: 'upload', platforms: [], keywords: [], matchedRuleSet: '审核规则', ruleSetDescription: '', status: '等待确认', confirmed: false, uploadManifest: upload };
const preview: ConfirmationPreview = { draft_id: 'draft', draft_revision: 2, title: draft.taskName, objective: draft.subject, mode: 'upload', platform: 'local', upload_manifest: upload, resolved_search_terms: [], creator_url: '', recall_plan: { strategy: 'none', lexicon_id: '', lexicon_title: '', enabled_main_term_count: 0, enabled_main_terms: [], temporary_terms: [], source_lexicon_ids: [] }, ruleset_revision: { id: 'rule-v1', ruleset_id: 'rule', name: '审核规则', domain: 'risk', version: 1, enabled_rule_count: 1, content_hash: 'hash' }, max_notes: 10, max_posts_per_keyword: 30, max_comments_per_post: 20, can_confirm: true, blockers: [] };
const artifact = (files: UploadManifest, revision: number): InvestigationDraftArtifact => ({ artifact_type: 'investigation_draft', presentation_stage: 'confirmation', draft_id: 'draft', draft_revision: revision, draft: { id: 'draft', current_revision: revision, status: 'DRAFT', title: draft.taskName, objective: draft.subject, created_at: '', updated_at: '', confirmed_revision: null, confirmed_at: '', configuration: { schema_version: 'investigation-draft-config-v4', platform: 'local', investigation: { mode: 'upload', upload_manifest: files }, judgement: { strategy: 'existing_ruleset', ruleset_revision_id: 'rule-v1', expected_ruleset_version: 1, expected_ruleset_content_hash: 'hash' } } }, confirmation_preview: { ...preview, draft_revision: revision, upload_manifest: files }, suggestion: null });

test('upload confirmation keeps the full manifest behind a summary and preserves the confirmation gate', () => {
  const view = buildConfirmationCardView(draft, preview);
  expect(view.upload?.count).toBe(31);
  expect(view.upload?.files.map(file => file.id)).toEqual(upload.assets.map(file => file.id));
  const markup = renderToStaticMarkup(<TaskConfirmationCard draft={draft} preview={preview} onOpenConfig={() => {}} onStartExecution={() => {}} />);
  for (const label of ['已纳入 31 个文件', '查看文件清单', '审核规则', '识别违规宣传']) expect(markup).toContain(label);
  expect(markup).not.toContain('current-30.png');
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
  for (const label of ['待核对文件', '查看文件清单', '识别违规宣传', '审核规则']) expect(markup).toContain(label);
  expect(markup).not.toContain('current-30.png');
  for (const label of ['待选择平台', '本次实际搜索词', '采集平台单选']) expect(markup).not.toContain(label);
  expect(markup).toMatch(/<button[^>]*class="mt-button mt-button-primary"[^>]*>生成任务配置/);
  expect(markup).not.toMatch(/<button[^>]*disabled[^>]*>生成任务配置/);
  expect(renderToStaticMarkup(<TaskSuggestionCard {...props} isReadOnly />)).toMatch(/<button[^>]*disabled[^>]*>生成任务配置/);
  const blocked = { ...preview, blockers: [{ code: 'RULE_REQUIRED', message: '请选择规则', resource_id: '', resource_type: '', latest_safe_summary: {}, management_url: '' }] };
  expect(renderToStaticMarkup(<TaskSuggestionCard {...props} preview={blocked} />)).toMatch(/<button[^>]*disabled[^>]*>生成任务配置/);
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

function suggestionEntry(files: UploadManifest, label = '当前草案', isReadOnly = false) {
  return { label, draft: { ...draft, uploadManifest: files }, preview: { ...preview, upload_manifest: files }, isReadOnly };
}

async function mountSuggestions(page: Page, entries = [suggestionEntry(upload)]) {
  await page.route('**/api/auth/config', route => route.fulfill({ json: { enabled: false } }));
  await page.goto('/');
  await page.evaluate(async entries => {
    const load = (path: string) => import(path);
    const { mountUploadedSuggestions } = await load('/tests/uploadDraftPresentationMount.tsx');
    const host = document.createElement('div');
    host.id = 'upload-suggestion-fixture';
    document.body.replaceChildren(host);
    mountUploadedSuggestions(host, entries);
  }, entries);
}

async function updateSuggestions(page: Page, entries: ReturnType<typeof suggestionEntry>[]) {
  await page.evaluate(async entries => {
    const load = (path: string) => import(path);
    const { updateUploadedSuggestions } = await load('/tests/uploadDraftPresentationMount.tsx');
    updateUploadedSuggestions(entries);
  }, entries);
}

test('upload summary paginates every file in order without changing configuration or rules', async ({ page }) => {
  await mountSuggestions(page);
  const card = page.getByLabel('当前草案').getByLabel('任务建议卡片');
  await expect(card).toContainText(/31\s*个文件/);
  await expect(card).toContainText(/16\s*张图片.*15\s*个视频/);
  await expect(card.getByLabel('上传文件清单')).toBeHidden();
  await card.getByRole('button', { name: '查看文件清单', exact: true }).click();
  await expect(card.getByRole('button', { name: '上一页', exact: true })).toBeDisabled();
  const seen: string[] = [];
  for (let offset = 0; offset < upload.assets.length; offset += 6) {
    const rows = card.getByLabel('上传文件清单').getByRole('listitem');
    const expected = upload.assets.slice(offset, offset + 6);
    await expect(rows).toHaveCount(expected.length);
    for (let index = 0; index < expected.length; index++) {
      await expect(rows.nth(index)).toContainText(expected[index].filename);
      seen.push(expected[index].id);
    }
    if (offset + 6 < upload.assets.length) await card.getByRole('button', { name: '下一页', exact: true }).click();
  }
  expect(seen).toEqual(upload.assets.map(file => file.id));
  await expect(card.getByRole('button', { name: '下一页', exact: true })).toBeDisabled();
  await card.getByRole('button', { name: '上一页', exact: true }).click();
  await expect(card.getByLabel('上传文件清单').getByRole('listitem').first()).toContainText('current-24.png');
  await card.getByRole('button', { name: '收起清单', exact: true }).click();
  await expect(card.getByLabel('上传文件清单')).toBeHidden();
  const host = page.locator('#upload-suggestion-fixture');
  await expect(host).not.toHaveAttribute('data-generated');
  await expect(host).not.toHaveAttribute('data-platform-changes');
  await card.getByRole('button', { name: '查看规则详情', exact: true }).click();
  await expect(host).toHaveAttribute('data-rules-opened', '1');
  await card.getByRole('button', { name: '生成任务配置', exact: true }).click();
  await expect(host).toHaveAttribute('data-generated', '1');
});

test('changing attachments updates counts and clamps an out-of-range page without remounting', async ({ page }) => {
  await mountSuggestions(page);
  const card = page.getByLabel('当前草案').getByLabel('任务建议卡片');
  await card.getByRole('button', { name: '查看文件清单', exact: true }).click();
  for (let index = 0; index < 5; index++) await card.getByRole('button', { name: '下一页', exact: true }).click();
  await expect(card.getByLabel('上传文件清单')).toContainText('current-30.png');

  await updateSuggestions(page, [suggestionEntry(manifest('replacement', 2))]);
  await expect(card).toContainText(/2\s*个文件/);
  await expect(card).toContainText(/1\s*张图片.*1\s*个视频/);
  await expect(card.getByLabel('上传文件清单').getByRole('listitem')).toHaveCount(2);
  await expect(card.getByLabel('上传文件清单')).toContainText('replacement-0.png');
  await expect(card.getByLabel('上传文件清单')).not.toContainText('current-');

  await updateSuggestions(page, [suggestionEntry(manifest('replacement', 8))]);
  await expect(card).toContainText(/8\s*个文件/);
  await expect(card.getByLabel('上传文件清单').getByRole('listitem')).toHaveCount(6);
  await expect(card.getByLabel('上传文件清单').getByRole('listitem').first()).toContainText('replacement-0.png');
  await card.getByRole('button', { name: '下一页', exact: true }).click();
  await expect(card.getByLabel('上传文件清单').getByRole('listitem')).toHaveCount(2);
  await expect(card.getByLabel('上传文件清单')).toContainText('replacement-7.mp4');
  await updateSuggestions(page, [suggestionEntry(manifest('replacement', 0))]);
  await expect(card).toContainText(/0\s*个文件/);
  await expect(card).toContainText('暂无上传文件');
  await expect(card.getByLabel('上传文件清单')).toHaveCount(0);
});

test('historical and current upload cards keep independent manifests and browsing state', async ({ page }) => {
  await mountSuggestions(page, [suggestionEntry(manifest('historic', 8), '历史草案', true), suggestionEntry(manifest('current', 18))]);
  const historic = page.getByLabel('历史草案').getByLabel('任务建议卡片');
  const current = page.getByLabel('当前草案').getByLabel('任务建议卡片');
  await expect(current).toContainText(/18\s*个文件/);
  await expect(current).toContainText(/9\s*张图片.*9\s*个视频/);
  await historic.getByRole('button', { name: '查看文件清单', exact: true }).click();
  await historic.getByRole('button', { name: '下一页', exact: true }).click();
  await expect(historic.getByLabel('上传文件清单')).toContainText('historic-7.mp4');
  await expect(historic.getByRole('button', { name: '生成任务配置', exact: true })).toBeDisabled();
  await expect(current.getByLabel('上传文件清单')).toBeHidden();
  await current.getByRole('button', { name: '查看文件清单', exact: true }).click();
  await expect(current.getByLabel('上传文件清单').getByRole('listitem').first()).toContainText('current-0.png');
  await expect(current).not.toContainText('historic-');
  await expect(historic.getByLabel('上传文件清单').getByRole('listitem')).toHaveCount(2);
});

test('upload summary and expanded long filenames fit a 390px viewport', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const files = manifest('long', 18);
  files.assets[0].filename = 'long-filename-'.repeat(24) + '.png';
  await mountSuggestions(page, [suggestionEntry(files)]);
  const card = page.getByLabel('任务建议卡片');
  await expect(card).toContainText(/18\s*个文件/);
  await card.getByRole('button', { name: '查看文件清单', exact: true }).click();
  await expect(card.getByLabel('上传文件清单')).toContainText(files.assets[0].filename);
  const sizes = await card.evaluate(element => ({ width: element.getBoundingClientRect().width, scrollWidth: element.scrollWidth, clientWidth: element.clientWidth, pageWidth: document.documentElement.scrollWidth, viewport: window.innerWidth }));
  expect(sizes.width).toBeLessThanOrEqual(390);
  expect(sizes.scrollWidth).toBeLessThanOrEqual(sizes.clientWidth + 1);
  expect(sizes.pageWidth).toBeLessThanOrEqual(sizes.viewport + 1);
  await expect(card.getByRole('button', { name: '生成任务配置', exact: true })).toBeEnabled();
});

test('search, detail and creator suggestion fields and platform gate remain unchanged', async () => {
  const { TaskSuggestionCard } = await import('../src/features/investigation/TaskSuggestionCard');
  for (const mode of ['search', 'detail', 'creator'] as const) {
    const nextDraft = { ...draft, mode, platforms: ['dy' as const], keywords: ['原始检索词'], postUrl: 'https://www.douyin.com/video/123456789' };
    const nextPreview: ConfirmationPreview = { ...preview, mode, platform: 'dy', post_url: nextDraft.postUrl, creator_url: 'https://www.douyin.com/user/creator-fixture', resolved_search_terms: nextDraft.keywords };
    const props = { assistantContent: '已有调查流程', literalAssistantContent: true, shouldStream: false, showSuggestionCard: true, onStreamingComplete() {}, draft: nextDraft, preview: nextPreview, isReadOnly: false, onUpdatePlatforms() {}, onGenerateConfig() {}, onOpenAnalysisPlan() {} };
    const markup = renderToStaticMarkup(<TaskSuggestionCard {...props} />);
    expect(markup).toContain('采集平台单选');
    expect(markup).not.toContain('查看文件清单');
    expect(markup).toContain(mode === 'search' ? '原始检索词' : mode === 'detail' ? nextDraft.postUrl : nextPreview.creator_url);
    expect(markup).not.toMatch(/<button[^>]*disabled[^>]*>生成任务配置/);
    expect(renderToStaticMarkup(<TaskSuggestionCard {...props} draft={{ ...nextDraft, platforms: [] }} />)).toMatch(/<button[^>]*disabled[^>]*>生成任务配置/);
  }
});

async function mountConfirmations(page: Page, entries: (ReturnType<typeof suggestionEntry> & { isConfirming?: boolean })[] = [suggestionEntry(upload)]) {
  await page.route('**/api/auth/config', route => route.fulfill({ json: { enabled: false } }));
  await page.goto('/');
  await page.evaluate(async entries => {
    const load = (path: string) => import(path);
    const { mountUploadedConfirmations } = await load('/tests/uploadDraftPresentationMount.tsx');
    const host = document.createElement('div');
    host.id = 'upload-confirmation-fixture';
    document.body.replaceChildren(host);
    mountUploadedConfirmations(host, entries);
  }, entries);
}

test('upload confirmation browses all files without starting, then preserves config and confirmation actions', async ({ page }) => {
  await mountConfirmations(page);
  const card = page.getByLabel('最终任务确认卡');
  const host = page.locator('#upload-confirmation-fixture');
  await expect(card).toContainText(/31\s*个文件/);
  await expect(card).toContainText(/16\s*张图片.*15\s*个视频/);
  await expect(card.getByLabel('上传文件清单')).toBeHidden();
  const toggle = card.getByRole('button', { name: '查看文件清单', exact: true });
  await expect(toggle).toHaveAttribute('aria-expanded', 'false');
  await toggle.click();
  await expect(card.getByRole('button', { name: '收起清单', exact: true })).toHaveAttribute('aria-expanded', 'true');
  await expect(card.getByRole('button', { name: '上一页', exact: true })).toBeDisabled();
  for (let offset = 0; offset < upload.assets.length; offset += 6) {
    const rows = card.getByLabel('上传文件清单').getByRole('listitem');
    const expected = upload.assets.slice(offset, offset + 6);
    await expect(rows).toHaveCount(expected.length);
    for (let index = 0; index < expected.length; index++) await expect(rows.nth(index)).toContainText(expected[index].filename);
    if (offset + 6 < upload.assets.length) await card.getByRole('button', { name: '下一页', exact: true }).click();
  }
  await expect(card.getByRole('button', { name: '下一页', exact: true })).toBeDisabled();
  await expect(host).not.toHaveAttribute('data-started');
  await card.getByRole('button', { name: '收起清单', exact: true }).click();
  await expect(card.getByLabel('上传文件清单')).toBeHidden();
  await card.getByRole('button', { name: '查看完整配置', exact: true }).click();
  await expect(host).toHaveAttribute('data-config-opened', '1');
  await expect(host).not.toHaveAttribute('data-started');
  await card.getByRole('button', { name: '确认并开始调查', exact: true }).click();
  await expect(host).toHaveAttribute('data-started', '1');
});

test('upload confirmation retains readonly, blocker, can-confirm and confirming gates', async ({ page }) => {
  const base = suggestionEntry(manifest('gate', 2));
  await mountConfirmations(page, [
    { ...base, label: '历史配置门控', isReadOnly: true },
    { ...base, label: '缺少规则门控', preview: { ...base.preview, blockers: [{ code: 'RULE_REQUIRED', message: '请选择规则', resource_id: '', resource_type: '', latest_safe_summary: {}, management_url: '' }] } },
    { ...base, label: '不可确认门控', preview: { ...base.preview, can_confirm: false } },
    { ...base, label: '正在确认门控', isConfirming: true }
  ]);
  for (const label of ['历史配置门控', '缺少规则门控', '不可确认门控', '正在确认门控']) {
    const card = page.getByLabel(label).getByLabel('最终任务确认卡');
    await expect(card.getByRole('button', { name: label === '正在确认门控' ? '确认中' : '确认并开始调查', exact: true })).toBeDisabled();
    await card.getByRole('button', { name: '查看文件清单', exact: true }).click();
    await expect(card.getByLabel('上传文件清单')).toContainText('gate-1.mp4');
    await expect(card.getByRole('button', { name: '查看完整配置', exact: true })).toBeEnabled();
  }
  await expect(page.getByLabel('历史配置门控').locator('.task-final-ready-state')).toHaveText('历史配置');
  await expect(page.getByLabel('缺少规则门控').getByRole('alert')).toContainText('当前配置暂时无法继续');
  await expect(page.locator('#upload-confirmation-fixture')).not.toHaveAttribute('data-started');
});

test('historical and current confirmation summaries keep independent file snapshots and page state', async ({ page }) => {
  await mountConfirmations(page, [suggestionEntry(manifest('historic', 8), '历史确认', true), suggestionEntry(manifest('current', 18), '当前确认')]);
  const historic = page.getByLabel('历史确认').getByLabel('最终任务确认卡');
  const current = page.getByLabel('当前确认').getByLabel('最终任务确认卡');
  await expect(current).toContainText(/18\s*个文件/);
  await historic.getByRole('button', { name: '查看文件清单', exact: true }).click();
  await historic.getByRole('button', { name: '下一页', exact: true }).click();
  await expect(historic.getByLabel('上传文件清单').getByRole('listitem')).toHaveCount(2);
  await expect(historic.getByLabel('上传文件清单')).toContainText('historic-7.mp4');
  await expect(current.getByLabel('上传文件清单')).toBeHidden();
  await current.getByRole('button', { name: '查看文件清单', exact: true }).click();
  await expect(current.getByLabel('上传文件清单').getByRole('listitem').first()).toContainText('current-0.png');
  await expect(current).not.toContainText('historic-');
  await expect(historic.getByRole('button', { name: '确认并开始调查', exact: true })).toBeDisabled();
  await expect(current.getByRole('button', { name: '确认并开始调查', exact: true })).toBeEnabled();
  expect(await historic.getByRole('button', { name: '收起清单', exact: true }).getAttribute('aria-controls'))
    .not.toBe(await current.getByRole('button', { name: '收起清单', exact: true }).getAttribute('aria-controls'));
});

test('upload confirmation keeps a long objective readable and long filenames within 390px', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const files = manifest('long', 18);
  files.assets[0].filename = 'long-filename-'.repeat(24) + '.png';
  const entry = suggestionEntry(files);
  entry.preview.objective = '审核上传视频与图片的内容，逐一检查画面和语音。'.repeat(8) + 'long-objective-'.repeat(30);
  await mountConfirmations(page, [entry]);
  const card = page.getByLabel('最终任务确认卡');
  await expect(card).toContainText(entry.preview.objective);
  const objective = card.getByText(entry.preview.objective, { exact: true });
  const layout = await objective.evaluate(element => {
    const rect = element.getBoundingClientRect();
    const card = element.closest('[aria-label="最终任务确认卡"]')!;
    return { objectiveWidth: rect.width, cardWidth: card.getBoundingClientRect().width, weight: Number(getComputedStyle(element).fontWeight) };
  });
  expect(layout.objectiveWidth).toBeGreaterThan(layout.cardWidth * 0.75);
  expect(layout.weight).toBeLessThanOrEqual(500);
  await card.getByRole('button', { name: '查看文件清单', exact: true }).click();
  await expect(card.getByLabel('上传文件清单')).toContainText(files.assets[0].filename);
  const sizes = await card.evaluate(element => ({ width: element.getBoundingClientRect().width, scrollWidth: element.scrollWidth, clientWidth: element.clientWidth, pageWidth: document.documentElement.scrollWidth, viewport: window.innerWidth }));
  expect(sizes.width).toBeLessThanOrEqual(390);
  expect(sizes.scrollWidth).toBeLessThanOrEqual(sizes.clientWidth + 1);
  expect(sizes.pageWidth).toBeLessThanOrEqual(sizes.viewport + 1);
});

test('search, detail and creator confirmation cards preserve their original fields', () => {
  for (const mode of ['search', 'detail', 'creator'] as const) {
    const nextDraft = { ...draft, mode, platforms: ['dy' as const], keywords: ['原始检索词'], postUrl: 'https://www.douyin.com/video/123456789' };
    const nextPreview: ConfirmationPreview = { ...preview, mode, platform: 'dy', post_url: nextDraft.postUrl, creator_url: 'https://www.douyin.com/user/creator-fixture', resolved_search_terms: nextDraft.keywords };
    const props = { draft: nextDraft, preview: nextPreview, onOpenConfig() {}, onStartExecution() {} };
    const markup = renderToStaticMarkup(<TaskConfirmationCard {...props} />);
    for (const label of ['采集平台', '抖音', '调查目标', '审核规则', '采集数量']) expect(markup).toContain(label);
    expect(markup).toContain(mode === 'search' ? '原始检索词' : mode === 'detail' ? nextDraft.postUrl : nextPreview.creator_url);
    expect(markup).not.toContain('查看文件清单');
    expect(markup).not.toMatch(/<button[^>]*disabled[^>]*>[\s\S]*确认并开始调查/);
    const readonly = renderToStaticMarkup(<TaskConfirmationCard {...props} isReadOnly />);
    expect(readonly).toContain('等待确认');
    expect(readonly).toMatch(/<button[^>]*disabled[^>]*>[\s\S]*确认并开始调查/);
  }
});
