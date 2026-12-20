import { expect, type Page } from '@playwright/test';

export const TEST_T2I_TOOL_ID = 'test:text-to-image:test-model';
export const TEST_T2I_TOOL_URL = `/tools/${TEST_T2I_TOOL_ID}`;
export const TEST_I2I_TOOL_ID = 'test:image-to-image:test-edit';
export const TEST_I2I_TOOL_URL = `/tools/${TEST_I2I_TOOL_ID}`;
export const TEST_UPSCALE_TOOL_ID = 'test:upscale-image:test-upscale';
export const TEST_UPSCALE_TOOL_URL = `/tools/${TEST_UPSCALE_TOOL_ID}`;

type MediaItem = {
  id: number;
  /** The Asset the media is the head of; what the image editor route takes. */
  asset_id?: number;
  /** The backing MediaItem id on asset-shaped payloads (e.g. GET /api/collections/:id). */
  media_id?: number;
  file_hash?: string;
  file_path?: string;
  width?: number;
  height?: number;
  generation_metadata?: string | null;
  markers?: { id: number; name: string }[];
};

type Marker = {
  id: number;
  name: string;
};

type Project = {
  id: number;
  name: string;
  asset_count?: number;
  chat_count?: number;
  collection_count?: number;
};

type Collection = {
  id: number;
  name: string;
  project_id?: number | null;
  sections: CollectionSection[];
  asset_count?: number;
};

type CollectionSection = {
  id: number;
  name?: string | null;
  is_default: boolean;
  is_collapsed: boolean;
  display_order: number;
  items: MediaItem[];
  item_count: number;
};

type Chat = {
  id: number;
  name: string;
  project_id?: number | null;
  deleted_at?: string | null;
};

type ChatItem = {
  id: number;
  chat_id: number;
  item_type: string;
  message_text?: string | null;
  item_metadata?: Record<string, unknown> | null;
};

export async function waitForShell(page: Page) {
  await continueWithoutAccountIfNeeded(page);
  await expect(page.getByText('Assets', { exact: true }).first()).toBeVisible({ timeout: 10000 });
  await expect(page.getByText('Tools', { exact: true }).first()).toBeVisible();
}

export async function expectTestTextToImageTool(page: Page) {
  const tools = await apiJSON<Array<{ full_tool_id: string; name?: string; metadata?: Record<string, unknown> }>>(
    page,
    '/api/tools/providers/tools',
  );
  const toolIds = tools.map((tool) => tool.full_tool_id);
  if (!toolIds.includes(TEST_T2I_TOOL_ID)) {
    throw new Error(`Acceptance test provider did not expose ${TEST_T2I_TOOL_ID}. Available tools: ${toolIds.join(', ') || '(none)'}`);
  }
  await expect(page.getByText('Test Text-to-Image')).toBeVisible({ timeout: 10000 });
}

export async function goToBrowse(page: Page) {
  await page.goto('/browse');
  await waitForShell(page);
  const homeHeading = page.getByRole('heading', { name: 'What would you like to create today?' });
  const uploadButton = page.getByTitle('Upload assets');
  if (await homeHeading.isVisible({ timeout: 1000 }).catch(() => false)) {
    await page.getByRole('link', { name: 'View all' }).first().click();
  }
  if (!(await uploadButton.isVisible({ timeout: 3000 }).catch(() => false))) {
    await page.getByRole('button', { name: 'Assets' }).click();
  }
  await expect(page).toHaveURL(/\/browse/, { timeout: 10000 });
  await expect(homeHeading).toBeHidden({ timeout: 10000 });
  await expect(uploadButton).toBeVisible({ timeout: 10000 });
}

export async function openTool(page: Page, projectId?: number) {
  await openToolById(page, TEST_T2I_TOOL_ID, projectId);
}

export async function openToolById(page: Page, toolId: string, projectId?: number, extraQuery: Record<string, string> = {}) {
  const query = new URLSearchParams(extraQuery);
  query.set('project_id', projectId == null ? '0' : String(projectId));
  const suffix = query.toString() ? `?${query.toString()}` : '';
  const toolUrl = `/tools/${toolId}`;
  const url = `${toolUrl}${suffix}`;
  await page.goto(url);
  await continueWithoutAccountIfNeeded(page);
  if (!page.url().includes(toolUrl)) {
    await page.goto(url);
  }
  await expect(toolRunButton(page)).toBeVisible({ timeout: 10000 });
}

export async function openPromptToolById(page: Page, toolId: string, projectId?: number, extraQuery: Record<string, string> = {}) {
  await openToolById(page, toolId, projectId, extraQuery);
  await promptInput(page).waitFor({ state: 'visible', timeout: 30000 });
  await expect(toolRunButton(page)).toBeEnabled({ timeout: 10000 });
}

export async function submitGeneration(page: Page, prompt: string) {
  await dismissReadinessPanelIfNeeded(page);
  await disablePromptTransforms(page);
  await promptInput(page).fill(prompt);
  // Readiness is fetched asynchronously after route settlement. On a fresh
  // acceptance profile the overlay can appear after openTool() has already
  // dismissed it, so close it again at the actual interaction boundary.
  await dismissReadinessPanelIfNeeded(page);
  const runButton = toolRunButton(page);
  await expect(runButton).toBeEnabled({ timeout: 10000 });
  await runButton.click();
}

export function toolRunButton(page: Page) {
  return page.locator('#tool-header-slot').getByTestId('tool-run-button');
}

async function disablePromptTransforms(page: Page) {
  const enhanceButton = page.getByRole('button', { name: /^Enhance(?: Prompt)?$/ }).first();
  if (await enhanceButton.isVisible({ timeout: 1000 }).catch(() => false)) {
    const isActive = await enhanceButton.evaluate((el) => el.getAttribute('aria-pressed') === 'true');
    if (isActive) await enhanceButton.click();
  }

  const translateButton = page.getByRole('button', { name: /Translate Prompt|Simplified Chinese|Traditional Chinese|Japanese|Korean|English/ }).first();
  if (await translateButton.isVisible({ timeout: 1000 }).catch(() => false)) {
    const isActive = await translateButton.evaluate((el) => el.className.includes('text-blue-500'));
    if (isActive) {
      await translateButton.click();
      await page.getByRole('button', { name: 'Off' }).click();
    }
  }
}

export async function setBatchSize(page: Page, size: number) {
  const toolbar = page.locator('#tool-header-slot');
  await toolbar.getByRole('button', { name: 'Batch size' }).click();
  const input = toolbar.getByRole('spinbutton');
  await input.fill(String(size));
  await input.press('Enter');
  await expect(toolRunButton(page)).toContainText(`×${size}`, { timeout: 5000 });
}

export async function generateMedia(page: Page, prompt: string, projectId?: number): Promise<MediaItem> {
  await openTool(page, projectId);
  await submitGeneration(page, prompt);
  const media = await waitForGeneratedMedia(page, { prompt, projectId });
  return media[0];
}

export async function waitForQueueImage(page: Page) {
  await page.locator('.bg-surface-overlay').filter({ hasText: 'Queue' }).locator('img').first()
    .waitFor({ state: 'visible', timeout: 30000 });
}

export async function openMediaFromBrowse(page: Page, media: Pick<MediaItem, 'id' | 'asset_id'>) {
  await goToBrowse(page);
  const assetId = media.asset_id ?? media.id;
  const gridItem = page.getByTestId(`media-grid-item-${assetId}`);
  await expect(gridItem).toBeVisible({ timeout: 30000 });
  await gridItem.click();
  await expect(page.getByTestId('media-info-panel')).toBeVisible({ timeout: 10000 });
}

export async function apiJSON<T>(page: Page, path: string, init: RequestInit = {}): Promise<T> {
  const profileId = await page.evaluate(() => localStorage.getItem('profileId'));
  const response = await page.request.fetch(path, {
    ...init,
    headers: {
      'Content-Type': 'application/json',
      ...(profileId ? { 'X-Profile-ID': profileId } : {}),
      ...(init.headers || {}),
    },
  });
  if (!response.ok()) {
    throw new Error(`${init.method || 'GET'} ${path} failed with ${response.status()}: ${await response.text()}`);
  }
  return response.json() as Promise<T>;
}

export async function createProject(page: Page, name: string): Promise<{ id: number; name: string }> {
  return apiJSON(page, '/api/projects', {
    method: 'POST',
    data: { name },
  } as any);
}

export async function listProjects(page: Page): Promise<Project[]> {
  return apiJSON(page, '/api/projects');
}

export async function getProject(page: Page, projectId: number): Promise<Project> {
  return apiJSON(page, `/api/projects/${projectId}`);
}

export async function updateProject(page: Page, projectId: number, data: Record<string, unknown>): Promise<Project> {
  return apiJSON(page, `/api/projects/${projectId}`, { method: 'PUT', data } as any);
}

export async function deleteProject(page: Page, projectId: number) {
  return apiJSON(page, `/api/projects/${projectId}`, { method: 'DELETE' });
}

export async function addMediaToProject(page: Page, projectId: number, mediaIds: number[]) {
  return apiJSON(page, `/api/projects/${projectId}/assets`, {
    method: 'POST',
    data: { media_ids: mediaIds },
  } as any);
}

export async function removeMediaFromProject(page: Page, projectId: number, mediaId: number) {
  return apiJSON(page, `/api/projects/${projectId}/assets/${mediaId}`, { method: 'DELETE' });
}

export async function waitForGeneratedMedia(
  page: Page,
  options: { prompt?: string; projectId?: number; expectedCount?: number; toolId?: string } = {},
): Promise<MediaItem[]> {
  const query = new URLSearchParams({
    page: '1',
    page_size: '20',
    tool_id: options.toolId ?? TEST_T2I_TOOL_ID,
    sort_by: 'created_desc',
  });
  if (options.prompt) query.set('prompt_query', options.prompt);
  if (options.projectId != null) query.set('project_id', String(options.projectId));

  const expectedCount = options.expectedCount ?? 1;
  let lastCount = 0;
  try {
    return await waitFor(async () => {
      const media = await apiJSON<{ items: MediaItem[] }>(page, `/api/media?${query.toString()}`);
      lastCount = media.items.length;
      return media.items.length >= expectedCount ? media.items : null;
    }, 30000, `generated media count >= ${expectedCount}`);
  } catch (err) {
    const detail = [
      `Timed out waiting for generated media count >= ${expectedCount}`,
      `last_count=${lastCount}`,
      `query=${query.toString()}`,
    ].join('; ');
    throw new Error(`${detail}; cause=${err instanceof Error ? err.message : String(err)}`);
  }
}

export async function listMedia(page: Page, params: Record<string, string | number | boolean>): Promise<MediaItem[]> {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    query.set(key, String(value));
  }
  const media = await apiJSON<{ items: MediaItem[] }>(page, `/api/media?${query.toString()}`);
  return media.items;
}

export async function getMedia(page: Page, mediaId: number, includeTrashed = false): Promise<MediaItem> {
  const suffix = includeTrashed ? '?include_trashed=true' : '';
  return apiJSON(page, `/api/media/${mediaId}${suffix}`);
}

export async function seedPendingToolInput(
  page: Page,
  toolId: string,
  mediaIds: number[],
  options: { projectId?: number; mode?: 'single' | 'batch'; field?: 'input_images' | 'input_videos' } = {},
) {
  await loadProfilesIntoPage(page);
  const entries: MediaItem[] = [];
  for (const mediaId of mediaIds) {
    const media = await getMedia(page, mediaId);
    entries.push({
      id: media.id,
      file_hash: media.file_hash,
      file_path: media.file_path,
      width: media.width,
      height: media.height,
    });
  }

  await page.evaluate(({ toolId, projectId, entries, mode, field }) => {
    const bundleId = localStorage.getItem('stimma_bundle_id') || '';
    const sandbox = localStorage.getItem('stimma_sandbox') || 'default';
    const prefix = bundleId ? `stimma_${bundleId}_${sandbox}` : 'stimma';
    const profileId = localStorage.getItem('profileId');
    const profiles = (window as any).__stimmaAcceptanceProfiles || [];
    const dbGuid = profiles.find((profile: any) => profile.id === profileId)?.db_guid || profileId;
    const scopedToolId = projectId ? `${toolId}__project_${projectId}` : toolId;
    const safeToolId = scopedToolId.replace(/:/g, '_');
    const key = `${prefix}_${dbGuid}_tool_${safeToolId}_pending_input`;
    const items = entries.map((entry: any) => ({
      mediaId: entry.id,
      hash: entry.file_hash,
      path: entry.file_path,
      filename: entry.file_path?.split('/').pop() || entry.file_hash,
      width: entry.width,
      height: entry.height,
    }));
    const value = mode === 'batch'
      ? { mode: 'batch', field: field || 'input_images', items }
      : { inputImages: items, appendImages: true };
    sessionStorage.setItem(key, JSON.stringify(value));
    sessionStorage.setItem(`__acceptance_pending_input_key_${safeToolId}`, key);
  }, {
    toolId,
    projectId: options.projectId ?? null,
    entries,
    mode: options.mode ?? 'single',
    field: options.field ?? 'input_images',
  });
}

export async function loadProfilesIntoPage(page: Page) {
  const response = await apiJSON<any[] | { profiles?: any[]; items?: any[] }>(page, '/api/profiles');
  const profiles = Array.isArray(response) ? response : (response.profiles || response.items || []);
  await page.evaluate((profiles) => {
    (window as any).__stimmaAcceptanceProfiles = profiles;
  }, profiles);
}

export async function openToolWithPendingInput(page: Page, toolId: string, projectId?: number) {
  await loadProfilesIntoPage(page);
  // Generic tool routes are resolved to a concrete workspace instance by the
  // router. Seed helpers deliberately start with the legacy uninstanced key
  // because they run before that route exists, so move the payload onto the
  // resolved instance before asking ToolView to consume it.
  await openToolById(page, toolId, projectId);
  const instanceId = new URL(page.url()).searchParams.get('instance');
  if (!instanceId) {
    throw new Error(`Tool route did not resolve an instance for ${toolId}`);
  }
  await page.evaluate(({ toolId, projectId, instanceId }) => {
    const projectSuffix = projectId ? `__project_${projectId}` : '';
    const safeToolId = `${toolId}${projectSuffix}`.replace(/:/g, '_');
    const markerKey = `__acceptance_pending_input_key_${safeToolId}`;
    const sourceKey = sessionStorage.getItem(markerKey);
    if (!sourceKey) {
      throw new Error(`No seeded pending-input key found for ${toolId}`);
    }
    const targetKey = sourceKey.replace(/_pending_input$/, `__i_${instanceId}_pending_input`);
    const pendingInput = sessionStorage.getItem(sourceKey);
    if (!pendingInput) {
      throw new Error(`No seeded pending input found for ${toolId}`);
    }
    sessionStorage.setItem(targetKey, pendingInput);
    sessionStorage.removeItem(sourceKey);
    sessionStorage.removeItem(markerKey);
  }, { toolId, projectId: projectId ?? null, instanceId });
  await openToolById(page, toolId, projectId, {
    instance: instanceId,
    loadInput: String(Date.now()),
  });
  await expect(page.locator('[data-drop-zone="media-picker-image"] img').first()).toBeVisible({ timeout: 30000 });
}

export function mediaSourceIds(media: MediaItem): number[] {
  if (!media.generation_metadata) return [];
  try {
    const parsed = JSON.parse(media.generation_metadata);
    return (parsed.source_inputs || [])
      .map((source: any) => Number(source.media_id))
      .filter((id: number) => Number.isFinite(id));
  } catch {
    return [];
  }
}

export async function waitForGeneratedFromSource(
  page: Page,
  toolId: string,
  sourceMediaIds: number[],
  expectedCount = 1,
): Promise<MediaItem[]> {
  return waitFor(async () => {
    const candidates = await listMedia(page, {
      page: 1,
      page_size: 50,
      tool_ids: toolId,
      sort_by: 'created_desc',
    });
    const matches: MediaItem[] = [];
    for (const candidate of candidates) {
      const media = await getMedia(page, candidate.id);
      const sourceIds = mediaSourceIds(media);
      if (sourceMediaIds.every((sourceId) => sourceIds.includes(sourceId))) {
        matches.push(media);
      }
    }
    return matches.length >= expectedCount ? matches : null;
  }, 30000);
}

export async function getMarkers(page: Page): Promise<Marker[]> {
  return apiJSON(page, '/api/markers');
}

export async function addMarkerToMedia(page: Page, mediaId: number, markerId: number) {
  return apiJSON(page, `/api/media/${mediaId}/markers/${markerId}`, { method: 'POST' });
}

export async function removeMarkerFromMedia(page: Page, mediaId: number, markerId: number) {
  return apiJSON(page, `/api/media/${mediaId}/markers/${markerId}`, { method: 'DELETE' });
}

export async function bulkMarkerOperation(page: Page, mediaIds: number[], markerId: number, add = true) {
  return apiJSON(page, '/api/media/batch/markers', {
    method: 'POST',
    data: { media_ids: mediaIds, marker_id: markerId, add },
  } as any);
}

export async function createCollection(page: Page, name: string, projectId?: number): Promise<{ id: number }> {
  return apiJSON(page, '/api/collections', {
    method: 'POST',
    data: { name, project_id: projectId ?? null },
  } as any);
}

export async function listCollections(page: Page, projectId?: number): Promise<Collection[]> {
  const suffix = projectId == null ? '' : `?project_id=${projectId}`;
  return apiJSON(page, `/api/collections${suffix}`);
}

export async function updateCollection(page: Page, collectionId: number, data: Record<string, unknown>): Promise<Collection> {
  return apiJSON(page, `/api/collections/${collectionId}`, { method: 'PUT', data } as any);
}

export async function deleteCollection(page: Page, collectionId: number) {
  return apiJSON(page, `/api/collections/${collectionId}`, { method: 'DELETE' });
}

export async function restoreCollection(page: Page, collectionId: number): Promise<Collection> {
  return apiJSON(page, `/api/collections/${collectionId}/restore`, { method: 'POST' });
}

export async function createCollectionSection(page: Page, collectionId: number, name: string): Promise<CollectionSection> {
  return apiJSON(page, `/api/collections/${collectionId}/sections`, {
    method: 'POST',
    data: { name },
  } as any);
}

export async function updateCollectionSection(page: Page, sectionId: number, data: Record<string, unknown>): Promise<CollectionSection> {
  return apiJSON(page, `/api/collections/sections/${sectionId}`, { method: 'PUT', data } as any);
}

export async function deleteCollectionSection(page: Page, sectionId: number) {
  return apiJSON(page, `/api/collections/sections/${sectionId}`, { method: 'DELETE' });
}

export async function reorderCollectionSections(page: Page, collectionId: number, sectionIds: number[]) {
  return apiJSON(page, `/api/collections/${collectionId}/sections/reorder`, {
    method: 'POST',
    data: { section_ids: sectionIds },
  } as any);
}

export async function addMediaToCollection(page: Page, collectionId: number, mediaIds: number[]) {
  return apiJSON(page, `/api/collections/${collectionId}/items`, {
    method: 'POST',
    data: { media_ids: mediaIds, section_id: null },
  } as any);
}

export async function removeMediaFromCollectionSection(page: Page, sectionId: number, mediaId: number) {
  return apiJSON(page, `/api/collections/sections/${sectionId}/items/${mediaId}`, { method: 'DELETE' });
}

export async function moveCollectionItem(
  page: Page,
  collectionId: number,
  mediaId: number,
  fromSectionId: number,
  toSectionId: number,
  targetIndex: number,
) {
  return apiJSON(page, `/api/collections/${collectionId}/items/move`, {
    method: 'POST',
    data: {
      media_id: mediaId,
      from_section_id: fromSectionId,
      to_section_id: toSectionId,
      target_index: targetIndex,
    },
  } as any);
}

export async function bulkRemoveCollectionItems(page: Page, collectionId: number, mediaIds: number[]) {
  return apiJSON(page, `/api/collections/${collectionId}/items/bulk-remove`, {
    method: 'POST',
    data: { media_ids: mediaIds },
  } as any);
}

export async function bulkMoveCollectionItems(page: Page, collectionId: number, mediaIds: number[], toSectionId: number) {
  return apiJSON(page, `/api/collections/${collectionId}/items/bulk-move`, {
    method: 'POST',
    data: { media_ids: mediaIds, to_section_id: toSectionId },
  } as any);
}

export async function getCollection(page: Page, collectionId: number): Promise<{
  id: number;
  sections: { id: number; items: MediaItem[]; item_count: number }[];
}> {
  return apiJSON(page, `/api/collections/${collectionId}`);
}

export async function trashMedia(page: Page, mediaId: number) {
  return apiJSON(page, `/api/media/${mediaId}`, { method: 'DELETE' });
}

export async function bulkTrashMedia(page: Page, mediaIds: number[]) {
  return apiJSON(page, '/api/media/batch/delete', {
    method: 'POST',
    data: { media_ids: mediaIds },
  } as any);
}

export async function listTrash(page: Page, params: Record<string, string | number | boolean> = {}): Promise<MediaItem[]> {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    query.set(key, String(value));
  }
  const suffix = query.toString() ? `?${query.toString()}` : '';
  const media = await apiJSON<{ items: MediaItem[] }>(page, `/api/trash${suffix}`);
  return media.items;
}

export async function restoreMedia(page: Page, mediaId: number) {
  return apiJSON(page, `/api/trash/${mediaId}/restore`, { method: 'POST' });
}

export async function bulkRestoreMedia(page: Page, mediaIds: number[]) {
  return apiJSON(page, '/api/trash/batch/restore', {
    method: 'POST',
    data: { media_ids: mediaIds },
  } as any);
}

export async function uploadMediaViaUI(page: Page, filePath: string, projectId?: number): Promise<MediaItem> {
  const suffix = projectId == null ? '' : `?project_id=${projectId}`;
  await page.goto(`/upload${suffix}`);
  await waitForShell(page);
  await expect(page.getByText('Drag files here to upload')).toBeVisible({ timeout: 30000 });

  const responsePromise = page.waitForResponse((response) => (
    response.url().includes('/generate/upload-bulk') && response.request().method() === 'POST'
  ));
  await page.locator('input[type="file"]').setInputFiles(filePath);
  const response = await responsePromise;
  if (!response.ok()) {
    throw new Error(`Upload failed with ${response.status()}: ${await response.text()}`);
  }
  const body = await response.json();
  const uploaded = body.results?.find((item: any) => item.status === 'success' && item.media_id);
  if (!uploaded) {
    throw new Error(`Upload did not return a successful media item: ${JSON.stringify(body)}`);
  }

  await expect(page.getByText('1 uploaded')).toBeVisible({ timeout: 30000 });
  await expect(page.locator('img').first()).toBeVisible({ timeout: 30000 });
  return getMedia(page, uploaded.media_id);
}

export async function createChat(page: Page, name: string, projectId?: number): Promise<Chat> {
  return apiJSON(page, '/api/chats', {
    method: 'POST',
    data: { name, project_id: projectId ?? null },
  } as any);
}

export async function listChats(page: Page, options: { includeDeleted?: boolean; projectId?: number } = {}) {
  const query = new URLSearchParams({ page: '1', page_size: '50' });
  if (options.includeDeleted) query.set('include_deleted', 'true');
  if (options.projectId != null) query.set('project_id', String(options.projectId));
  return apiJSON<{ items: Chat[]; total: number }>(page, `/api/chats?${query.toString()}`);
}

export async function getChat(page: Page, chatId: number): Promise<Chat> {
  return apiJSON(page, `/api/chats/${chatId}`);
}

export async function updateChat(page: Page, chatId: number, data: Record<string, unknown>): Promise<Chat> {
  return apiJSON(page, `/api/chats/${chatId}`, { method: 'PATCH', data } as any);
}

export async function deleteChat(page: Page, chatId: number) {
  return apiJSON(page, `/api/chats/${chatId}`, { method: 'DELETE' });
}

export async function restoreChat(page: Page, chatId: number): Promise<Chat> {
  return apiJSON(page, `/api/chats/${chatId}/restore`, { method: 'POST' });
}

export async function batchDeleteChats(page: Page, ids: number[]) {
  return apiJSON(page, '/api/chats/batch/delete', {
    method: 'POST',
    data: { ids },
  } as any);
}

export async function batchRestoreChats(page: Page, ids: number[]) {
  return apiJSON(page, '/api/chats/batch/restore', {
    method: 'POST',
    data: { ids },
  } as any);
}

export async function listChatItems(page: Page, chatId: number): Promise<ChatItem[]> {
  const response = await apiJSON<{ items: ChatItem[] }>(page, `/api/chats/${chatId}/items?visible_limit=500`);
  return response.items;
}

export async function waitForChatItem(
  page: Page,
  chatId: number,
  predicate: (item: ChatItem) => boolean,
): Promise<ChatItem> {
  return waitFor(async () => {
    const items = await listChatItems(page, chatId);
    return items.find(predicate) ?? null;
  }, 30000);
}

export async function sendChatMessage(page: Page, message: string) {
  const input = page.getByRole('textbox', { name: 'Type a message...' });
  await expect(input).toBeVisible({ timeout: 30000 });
  await expect(input).toBeEnabled({ timeout: 30000 });

  // A blind fill+Enter is racy: the composer's send handler silently no-ops while
  // the chat-model list is still resolving (sendMessage() returns early on
  // isChatModelUnavailable), leaving the text in the box and nothing sent — which
  // shows up downstream as the user message never appearing. Retry the submit
  // until it's actually accepted. The composer clears messageInput synchronously
  // once a send goes through, so an emptied box is the signal that it landed.
  await expect(async () => {
    if ((await input.inputValue()) !== message) {
      await input.fill(message);
      await expect(input).toHaveValue(message);
    }
    await input.press('Enter');
    await expect(input).toHaveValue('', { timeout: 2000 });
  }).toPass({ timeout: 30000 });
}

export async function waitFor<T>(check: () => Promise<T | null>, timeoutMs: number, label = 'condition'): Promise<T> {
  const deadline = Date.now() + timeoutMs;
  let lastError: unknown = null;
  while (Date.now() < deadline) {
    try {
      const value = await check();
      if (value) return value;
    } catch (err) {
      lastError = err;
    }
    await new Promise((resolve) => setTimeout(resolve, 500));
  }
  const suffix = lastError instanceof Error ? `; last_error=${lastError.message}` : '';
  throw new Error(`Timed out waiting for ${label} after ${timeoutMs}ms${suffix}`);
}

export function promptInput(page: Page) {
  return page.locator('.cm-content[contenteditable="true"]').first();
}

export async function continueWithoutAccountIfNeeded(page: Page) {
  const shell = page.getByText('Assets', { exact: true }).first();
  const getStarted = page.getByRole('button', { name: 'Get started' }).first();
  const deadline = Date.now() + 30000;

  while (Date.now() < deadline) {
    if (await shell.isVisible({ timeout: 250 }).catch(() => false)) {
      await dismissReadinessPanelIfNeeded(page);
      return;
    }
    if (await getStarted.isVisible({ timeout: 250 }).catch(() => false)) {
      await getStarted.click();
      await expect(shell).toBeVisible({ timeout: 30000 });
      await dismissReadinessPanelIfNeeded(page);
      return;
    }
  }
  throw new Error('Timed out waiting for either onboarding or the application shell');
}

// The readiness panel is expected on a fresh unentitled profile (the
// acceptance sandbox has a test tool provider but no agent LLM). It overlays
// the shell on every full page load, so dismiss it wherever we settle a load.
async function dismissReadinessPanelIfNeeded(page: Page) {
  const dismiss = page.getByTestId('readiness-dismiss');
  if (await dismiss.waitFor({ state: 'visible', timeout: 1500 }).then(() => true).catch(() => false)) {
    await dismiss.click();
    await expect(page.getByTestId('readiness-panel')).toBeHidden({ timeout: 5000 });
  }
}

/**
 * Enters a working context through the sidebar. Everything lists recent
 * projects in its Projects section (older ones behind "All projects"); inside
 * a project, the project header opens the switcher and "‹ stimma" leaves.
 */
export async function chooseContext(page: Page, name: string) {
  const sidebar = page.locator('.navigation-sidebar');
  const back = sidebar.getByRole('button', { name: 'Back to everything', exact: true });
  if (name === 'Everything') {
    if (await back.isVisible()) await back.click();
    await expect(back).toHaveCount(0);
    return;
  }
  if (await back.isVisible()) {
    await sidebar.getByRole('button', { name: 'Working context', exact: true }).click();
    await page.getByRole('dialog', { name: 'Choose a project' }).getByRole('button', { name, exact: true }).click();
  } else {
    const projects = sidebar.getByRole('region', { name: 'Projects' });
    const row = projects.getByRole('button', { name, exact: true });
    const all = projects.getByRole('button', { name: /^All projects/ });
    // The list refreshes when projects change; wait for whichever path appears.
    await expect(row.or(all).first()).toBeVisible();
    if (await row.isVisible()) {
      await row.click();
    } else {
      await all.click();
      await page.getByRole('dialog', { name: 'Choose a project' }).getByRole('button', { name, exact: true }).click();
    }
  }
  await expect(sidebar.getByRole('button', { name: 'Working context', exact: true })).toHaveText(name);
}

/** The sidebar header names the project, or shows the stimma row in Everything. */
export async function expectContext(page: Page, name: string) {
  const sidebar = page.locator('.navigation-sidebar');
  if (name === 'Everything') {
    await expect(sidebar.getByRole('button', { name: 'Back to everything', exact: true })).toHaveCount(0);
    await expect(sidebar.getByRole('region', { name: 'Projects' })).toBeVisible();
  } else {
    await expect(sidebar.getByRole('button', { name: 'Working context', exact: true })).toHaveText(name);
  }
}
