import { type Page } from '@playwright/test';
import { expect, test } from '../helpers/testbed';
import {
  addMediaToCollection,
  apiJSON,
  createCollection,
  generateMedia,
  openToolWithPendingInput,
  seedPendingToolInput,
  toolRunButton,
  TEST_UPSCALE_TOOL_ID,
  waitForShell,
} from '../helpers/app';

type Item = { asset_id: number; media_id: number; width: number; height: number; revision_count?: number };

/** Move between screens inside the running app, so open editors stay open. */
async function visit(page: Page, path: string) {
  await page.evaluate((to) => {
    history.pushState({}, '', to);
    dispatchEvent(new PopStateEvent('popstate', { state: {} }));
  }, path);
}

const item = (page: Page, assetId: number) => apiJSON<Item>(page, `/api/assets/item/${assetId}/browser`);
const ratio = (size: { width: number; height: number }) => Math.round((size.width / size.height) * 10) / 10;

async function cropTo(page: Page, aspect: string) {
  // The editor reopens on the tool used last, once it has loaded.
  const preset = page.getByRole('button', { name: aspect, exact: true });
  const remembered = await preset.waitFor({ timeout: 2000 }).then(() => true, () => false);
  if (!remembered) await page.getByRole('button', { name: 'Crop', exact: true }).click();
  await preset.click();
  await expect(page.locator('[data-op-id]')).toHaveCount(1);
}

/** Open an older version from the slideshow's list and find its crop still editable. */
async function editVersion(page: Page, number: number) {
  const version = page.getByTestId('media-info-panel').getByLabel(`View version ${number}`, { exact: true });
  await version.hover();
  await version.getByRole('button', { name: 'More actions' }).click();
  await page.getByText('Edit from this version', { exact: true }).click();
  await expect(page.locator('[data-older-version]')).toBeVisible();
  await expect(page.locator('[data-op-id]')).toHaveCount(1);
}

test('an upscale gets the crop still open in the editor, and editing starts fresh on it', async ({ page }) => {
  await page.goto('/browse');
  await waitForShell(page);
  const source = await generateMedia(page, `acceptance crop then upscale ${Date.now()}`);
  const assetId = (await apiJSON<Item>(page, `/api/media/${source.id}`)).asset_id;
  const original = await item(page, assetId);
  expect(ratio(original)).not.toBe(1.8);

  // The tool holds the original before it is cropped.
  await seedPendingToolInput(page, TEST_UPSCALE_TOOL_ID, [source.id]);
  await openToolWithPendingInput(page, TEST_UPSCALE_TOOL_ID);
  await expect(page.locator('[data-drop-zone="media-picker-image"]').getByText('1/1')).toBeVisible();
  const toolPath = await page.evaluate(() => location.pathname + location.search);

  await visit(page, `/edit-image/${assetId}`);
  await cropTo(page, '16:9');
  await visit(page, toolPath);
  await toolRunButton(page).click();

  await expect.poll(async () => (await item(page, assetId)).width, { timeout: 30000 }).toBeGreaterThan(original.width);
  const upscaled = await item(page, assetId);
  expect(ratio(upscaled)).toBe(1.8);

  // Nothing is left of the editor's picture: the slideshow shows the file.
  await visit(page, '/browse');
  const tile = page.getByTestId(`media-grid-item-${assetId}`);
  await expect(tile.locator('img').first()).not.toHaveAttribute('src', /^data:/);
  await tile.click();
  const picture = page.locator('[data-gallery-picture]');
  await expect(picture.locator('img')).toBeVisible();
  await expect(picture.locator('canvas')).toHaveCount(0);

  // Edit starts over on the upscale; the crop waits with the version it made.
  await page.getByTestId('media-info-panel').getByRole('button', { name: 'Edit', exact: true }).click();
  await expect(page).toHaveURL(new RegExp(`/edit-image/${assetId}`));
  await expect(page.locator('canvas').first()).toBeVisible();
  await expect(page.locator('[data-op-id]')).toHaveCount(0);
  await expect(page.locator('[data-older-version]')).toHaveCount(0);
  await cropTo(page, '1:1');
  await visit(page, '/browse');
  await expect.poll(async () => ratio(await item(page, assetId))).toBe(1);
  expect((await item(page, assetId)).height).toBe(upscaled.height);

  await editVersion(page, 2);
});

test('an upscale landing under an open crop shows everywhere, and says so in the editor', async ({ page }) => {
  await page.goto('/browse');
  await waitForShell(page);
  const source = await generateMedia(page, `acceptance upscale under edit ${Date.now()}`);
  const assetId = (await apiJSON<Item>(page, `/api/media/${source.id}`)).asset_id;
  await visit(page, `/edit-image/${assetId}`);
  await cropTo(page, '16:9');

  // Something outside this window adds a version while the crop is unsaved.
  await apiJSON(page, '/api/generate/submit', {
    method: 'POST',
    data: {
      tool_id: TEST_UPSCALE_TOOL_ID,
      task_type: 'upscale-image',
      generator_instance_id: 'acceptance-elsewhere',
      folder_path: '',
      parameters: { input_images: [source.file_path], input_media_ids: [source.id], scale: 2 },
      output_disposition: 'revision',
      output_context_kind: 'asset',
      output_context_id: String(assetId),
    },
  } as RequestInit);
  await expect(page.locator('[data-older-version]')).toBeVisible({ timeout: 30000 });
  const upscaled = await item(page, assetId);

  await visit(page, '/browse');
  const tile = page.getByTestId(`media-grid-item-${assetId}`);
  await expect(tile.locator('img').first()).not.toHaveAttribute('src', /^data:/);
  await tile.click();
  const picture = page.locator('[data-gallery-picture]');
  await expect(picture.locator('img')).toBeVisible();
  await expect(picture.locator('canvas')).toHaveCount(0);
  expect((await item(page, assetId)).media_id).toBe(upscaled.media_id);

  // Back in the editor: the upscale, with nothing on it. The crop is under Versions.
  await visit(page, `/edit-image/${assetId}`);
  await expect(page.locator('[data-older-version]')).toHaveCount(0);
  await expect(page.locator('[data-op-id]')).toHaveCount(0);
  await visit(page, '/browse');
  await editVersion(page, 1);
});

test('a run waits when the open edits cannot be saved', async ({ page }) => {
  await page.goto('/browse');
  await waitForShell(page);
  const source = await generateMedia(page, `acceptance unsaved edits ${Date.now()}`);
  const assetId = (await apiJSON<Item>(page, `/api/media/${source.id}`)).asset_id;
  await seedPendingToolInput(page, TEST_UPSCALE_TOOL_ID, [source.id]);
  await openToolWithPendingInput(page, TEST_UPSCALE_TOOL_ID);
  await expect(page.locator('[data-drop-zone="media-picker-image"]').getByText('1/1')).toBeVisible();
  const toolPath = await page.evaluate(() => location.pathname + location.search);

  const runs: string[] = [];
  page.on('request', (request) => { if (request.url().includes('/api/generate/submit')) runs.push(request.url()); });
  await page.route('**/api/media/save-edit', route => route.fulfill({ status: 500, json: { detail: 'disk full' } }));
  await visit(page, `/edit-image/${assetId}`);
  await cropTo(page, '16:9');
  await visit(page, toolPath);
  await toolRunButton(page).click();
  await expect(page.getByText(/edits to this image couldn’t be saved/).first()).toBeVisible();
  expect(runs).toEqual([]);

  // Saved, but the edited picture can't be read: still not the old one.
  await page.unroute('**/api/media/save-edit');
  const otherMedia = new RegExp(`/api/media/(?!${source.id}(?:\\?|$))\\d+(?:\\?|$)`);
  await page.route(otherMedia, route => route.fulfill({ status: 500, json: { detail: 'busy' } }));
  const refused = page.waitForResponse(response => otherMedia.test(response.url()) && response.status() === 500);
  await toolRunButton(page).click();
  await refused;
  await page.waitForTimeout(1000);
  expect(runs).toEqual([]);
  expect((await item(page, assetId)).revision_count).toBe(2);

  // Once that works again, the same Run upscales the crop.
  await page.unroute(otherMedia);
  await toolRunButton(page).click();
  await expect.poll(async () => (await item(page, assetId)).revision_count, { timeout: 30000 }).toBe(3);
  expect(ratio(await item(page, assetId))).toBe(1.8);
});

// The first search in a fresh library loads the visual model, and pictures wait behind it.
const timeout = 30000;

const currentHash = async (page: Page, assetId: number) =>
  (await apiJSON<{ file_hash: string }>(page, `/api/assets/item/${assetId}/browser`)).file_hash;

/** How many visible pictures show this file, in the whole window or only in the page beside the sidebar. */
const showing = (target: Page, fileHash: string, { besideSidebar = false } = {}) =>
  target.locator('img:visible').evaluateAll((images, [wanted, beside]) => images.filter(image =>
    !(beside && image.closest('nav')) && (image as HTMLImageElement).src.includes(wanted as string)).length, [fileHash, besideSidebar]);

test('an edited picture is never stale where it was picked from', async ({ page, context }) => {
  test.setTimeout(180000);
  await page.goto('/browse');
  await waitForShell(page);
  const name = `acceptance stale ${Date.now()}`;
  const source = await generateMedia(page, name);
  const assetId = (await apiJSON<Item>(page, `/api/media/${source.id}`)).asset_id;
  const collection = await createCollection(page, name);
  await addMediaToCollection(page, collection.id, [source.id]);
  const hash = () => currentHash(page, assetId);

  // A second window has no editor lending it live pixels.
  const places = ['/browse', `/collections/${collection.id}`, '/collections', '/home', `/search?q=${encodeURIComponent(name)}`];
  const windows: Page[] = [];
  let previous = await hash();
  for (const place of places) {
    const other = await context.newPage();
    await other.goto(place);
    await expect.poll(() => showing(other, previous), { message: `${place} shows the original`, timeout }).toBeGreaterThan(0);
    windows.push(other);
  }

  const aspects = ['16:9', '4:3', '3:2', '16:9', '4:3'];
  for (const [index, place] of places.entries()) {
    await visit(page, place);
    await expect(page.locator('img:visible').first()).toBeVisible();
    await visit(page, `/edit-image/${assetId}`);
    await cropTo(page, aspects[index]);
    // Back at once, while leaving the editor is still saving.
    await visit(page, place);
    await expect.poll(hash, { timeout }).not.toBe(previous);
    const current = await hash();
    await expect.poll(() => showing(page, previous), { message: `${place} dropped the old picture`, timeout }).toBe(0);
    for (const [other, target] of windows.entries()) {
      await expect.poll(() => showing(target, current), { message: `${places[other]} in another window`, timeout }).toBeGreaterThan(0);
      await expect.poll(() => showing(target, previous), { message: `${places[other]} in another window`, timeout }).toBe(0);
    }
    previous = current;
  }

  // The open editor's own picture, in a window that isn't editing it.
  const { media_id } = await item(page, assetId);
  await expect(windows[0].locator(`img[src*="/media/${media_id}/thumbnail"]`)).toBeVisible({ timeout });
});

test('a screen still reading when an edit is saved ends up on the edit', async ({ page, context }) => {
  test.setTimeout(120000);
  await page.goto('/browse');
  await waitForShell(page);
  const name = `acceptance read across save ${Date.now()}`;
  const source = await generateMedia(page, name);
  const assetId = (await apiJSON<Item>(page, `/api/media/${source.id}`)).asset_id;
  const collection = await createCollection(page, name);
  await addMediaToCollection(page, collection.id, [source.id]);
  const places = ['/browse', `/collections/${collection.id}`, '/collections', '/home', `/search?q=${encodeURIComponent(name)}`];

  // Screens still reading when the save lands: everything they read is from before it.
  // The edit waits in the editor, so the reads are held only briefly and don't time out.
  await visit(page, `/edit-image/${assetId}`);
  await cropTo(page, '3:2');
  const before = await currentHash(page, assetId);
  let release = () => {};
  const saved = new Promise<void>((resolve) => { release = resolve; });
  const reading = await Promise.all(places.map(async (place) => {
    const other = await context.newPage();
    const held = new Set<string>();
    await other.route('**/api/**', async (route) => {
      const url = new URL(route.request().url());
      // The grid counts first (one item) and only then reads its tiles.
      const counting = url.searchParams.get('page_size') === '1';
      if (route.request().method() !== 'GET' || url.pathname.includes('/thumbnail') || counting) return route.continue();
      const response = await route.fetch();
      const json = (response.headers()['content-type'] || '').includes('json');
      if (json && (await response.text()).includes(before)) {
        held.add(url.pathname);
        await saved;
      }
      await route.fulfill({ response });
    });
    await other.goto(place);
    const own = { '/browse': '/api/assets/browse', '/home': '/api/assets/browse', '/collections': `/api/collections/${collection.id}` }[place]
      ?? (place.startsWith('/search') ? '/api/assets/search-groups' : `/api/collections/${collection.id}`);
    await expect.poll(() => [...held], { message: `${place} is reading`, timeout }).toContain(own);
    return other;
  }));
  await visit(page, '/browse');
  await expect.poll(() => currentHash(page, assetId), { timeout }).not.toBe(before);
  const landed = await currentHash(page, assetId);
  await page.waitForTimeout(500); // the announcement reaches every window first
  release();
  try {
    for (const [index, other] of reading.entries()) {
      await expect.poll(() => showing(other, landed, { besideSidebar: true }), { message: `${places[index]} read across the save`, timeout }).toBeGreaterThan(0);
      await expect.poll(() => showing(other, before), { message: `${places[index]} read across the save`, timeout }).toBe(0);
    }
  } finally {
    // A visual search may still be in flight.
    await Promise.all(reading.map(other => other.unrouteAll({ behavior: 'ignoreErrors' })));
  }
});
