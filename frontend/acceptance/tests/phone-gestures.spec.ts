import { mkdir, readFile } from 'node:fs/promises';
import type { CDPSession, Locator, Page } from '@playwright/test';
import { expect, test } from '../helpers/testbed';
import {
  apiJSON, createChat, createCollection, promptInput, TEST_I2I_TOOL_ID, waitForGeneratedMedia, waitForShell,
} from '../helpers/app';

// Press and hold picks library media up: let go for the menu, move to drag.
// Selecting is asked for, never fallen into (DESIGN.md §1.11).

const FOLD = { width: 752, height: 844 };

class Finger {
  constructor(private cdp: CDPSession) {}
  private send(type: string, point?: [number, number]) {
    return this.cdp.send('Input.dispatchTouchEvent', {
      type: type as any, touchPoints: point ? [{ x: point[0], y: point[1] }] : [],
    });
  }
  down(point: [number, number]) { return this.send('touchStart', point); }
  up() { return this.send('touchEnd'); }
  async move(from: [number, number], to: [number, number], steps = 8) {
    for (let i = 1; i <= steps; i++) {
      await this.send('touchMove', [from[0] + ((to[0] - from[0]) * i) / steps, from[1] + ((to[1] - from[1]) * i) / steps]);
    }
  }
}

async function centre(locator: Locator): Promise<[number, number]> {
  await expect(locator).toBeVisible({ timeout: 15000 });
  const box = (await locator.boundingBox())!;
  return [box.x + box.width / 2, box.y + box.height / 2];
}

async function shot(page: Page, name: string) {
  await mkdir('acceptance/phone-shots', { recursive: true });
  await page.screenshot({ path: `acceptance/phone-shots/gesture-${name}.png` });
}

const HOLD_MS = 600;
const menuOf = (page: Page) => page.locator('[data-context-menu][data-sheet-menu]');
const ghostOf = (page: Page) => page.locator('[data-touch-drag-ghost]');

async function upload(page: Page, count: number): Promise<{ asset: number; media: number }[]> {
  await page.goto('/browse');
  await waitForShell(page);
  const fixture = await readFile(new URL('../../public/logo.png', import.meta.url));
  const profileId = await page.evaluate(() => localStorage.getItem('profileId'));
  const items = [];
  for (let i = 0; i < count; i++) {
    const response = await page.request.post('/api/generate/upload-bulk', {
      headers: { 'X-Profile-ID': profileId! },
      multipart: { files: { name: `touch-${i}.png`, mimeType: 'image/png',
        buffer: Buffer.concat([fixture, Buffer.from(`\ntouch-${i}-${Date.now()}`)]) } },
    });
    const media = (await response.json()).results[0].media_id;
    items.push({ media, asset: (await apiJSON<any>(page, `/api/media/${media}`)).asset_id });
  }
  return items;
}

const tileOf = (page: Page, asset: number) => page.getByTestId(`media-grid-item-${asset}`);
const collectionIds = async (page: Page, id: number) => {
  const detail = await apiJSON<any>(page, `/api/collections/${id}`);
  return detail.sections.flatMap((s: any) => s.items.map((i: any) => i.asset_id ?? i.id)).sort();
};

test('press and hold brings the menu, and selecting starts only when asked', async ({ page, context }) => {
  const items = await upload(page, 4);
  await page.goto('/browse');
  const finger = new Finger(await context.newCDPSession(page));
  const tile = tileOf(page, items[3].asset);
  const at = await centre(tile);

  await finger.down(at);
  await page.waitForTimeout(HOLD_MS);
  await expect(tile).toHaveAttribute('data-touch-held', '');
  await expect(menuOf(page)).toHaveCount(0);
  await finger.up();
  await expect(menuOf(page)).toBeVisible();
  await expect(tile).not.toHaveClass(/\bselected\b/);
  await shot(page, 'menu');

  await page.getByTestId('menu-select').tap();
  await expect(tile).toHaveClass(/\bselected\b/);
  await expect(page.locator('.multi-select-action-bar')).toContainText(/^\s*1\b.*selected/);
  await page.locator('.multi-select-action-bar').getByRole('button').first().tap();
  await expect(tile).not.toHaveClass(/\bselected\b/);

  // The toolbar starts a selection with nothing picked; Back (Escape) leaves it.
  await page.getByTestId('browse-select').tap();
  await expect(page.getByTestId('selection-empty')).toBeVisible();
  await shot(page, 'select-empty');
  await page.keyboard.press('Escape');
  await expect(page.getByTestId('selection-empty')).toBeHidden();

  // A sideways slide picks every tile it crosses, and never pulls the drawer.
  await page.getByTestId('browse-select').tap();
  const row = await Promise.all([3, 2].map(i => centre(tileOf(page, items[i].asset))));
  await finger.down(row[0]);
  await finger.move(row[0], row[1], 4);
  await finger.up();
  await expect(page.locator('.multi-select-action-bar')).toContainText(/^\s*2\b.*selected/);
  await shot(page, 'slide-select');

  // A hold on a picked tile is the menu for all of them; a tap unpicks.
  await finger.down(at);
  await page.waitForTimeout(HOLD_MS);
  await finger.up();
  await expect(menuOf(page)).toContainText('2 items');
  await expect(page.getByTestId('menu-select')).toHaveCount(0);
  await page.keyboard.press('Escape');
  await expect(menuOf(page)).toBeHidden();
  await tile.tap();
  await tileOf(page, items[2].asset).tap();
  await expect(page.locator('.multi-select-action-bar')).toBeHidden();

  // The same hold on the open picture.
  const errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  await tile.tap();
  const picture = await centre(page.locator('img[fetchpriority="high"]').first());
  await finger.down(picture);
  await page.waitForTimeout(HOLD_MS);
  await finger.up();
  await expect(menuOf(page)).toBeVisible();
  expect(errors).toEqual([]);
});

for (const [name, viewport] of [['phone', null], ['fold', FOLD]] as const) {
  test(`dragging to a collection in the drawer, ${name}`, async ({ page, context }) => {
    if (viewport) await page.setViewportSize(viewport);
    const items = await upload(page, 3);
    const collection = await createCollection(page, `Touch ${name}`);
    await page.goto(`/collections/${collection.id}`);
    await waitForShell(page);
    await page.goto('/browse');
    const finger = new Finger(await context.newCDPSession(page));
    const at = await centre(tileOf(page, items[2].asset));

    // Letting go over nothing cancels.
    await finger.down(at);
    await page.waitForTimeout(HOLD_MS);
    await finger.move(at, [at[0] + 40, at[1] + 60]);
    await expect(ghostOf(page)).toBeVisible();
    await finger.up();
    await expect(ghostOf(page)).toHaveCount(0);
    await expect(menuOf(page)).toHaveCount(0);
    expect(await collectionIds(page, collection.id)).toEqual([]);

    // Two picked tiles travel together; the left edge opens the drawer.
    await page.getByTestId('browse-select').tap();
    await tileOf(page, items[2].asset).tap();
    await tileOf(page, items[1].asset).tap();
    await finger.down(at);
    await page.waitForTimeout(HOLD_MS);
    const edge: [number, number] = [8, 400];
    await finger.move(at, edge);
    const target = page.locator('.compact-drawer').getByText(`Touch ${name}`, { exact: true }).first();
    await expect.poll(async () => (await target.boundingBox())?.x ?? -1).toBeGreaterThan(0);
    await page.waitForTimeout(400);
    const drop = await centre(target);
    await finger.move(edge, drop);
    await page.waitForTimeout(150);
    await expect(ghostOf(page).locator('img'), 'a second drag still shows its picture').toHaveCount(1);
    await shot(page, `drawer-${name}`);
    await finger.up();
    await expect.poll(() => collectionIds(page, collection.id)).toEqual([items[1].asset, items[2].asset].sort());
    await expect.poll(async () => (await target.boundingBox())?.x ?? -1).toBeLessThan(0);
  });
}

test('dragging onto a tool in the drawer offers its inputs beside the finger', async ({ page, context }) => {
  await page.setViewportSize(FOLD);
  const items = await upload(page, 1);
  await page.goto(`/tools/${TEST_I2I_TOOL_ID}`);
  await waitForShell(page);
  await page.goto('/browse');
  const finger = new Finger(await context.newCDPSession(page));
  const at = await centre(tileOf(page, items[0].asset));
  await finger.down(at);
  await page.waitForTimeout(HOLD_MS);
  const edge: [number, number] = [8, 400];
  await finger.move(at, edge);
  const row = page.locator('.compact-drawer').getByText('Test Image to Image', { exact: true }).last();
  await expect.poll(async () => (await row.boundingBox())?.x ?? -1).toBeGreaterThan(0);
  await page.waitForTimeout(400);
  const over = await centre(row);
  await finger.move(edge, over);
  const panel = page.locator('[data-tool-drop-targets]');
  await expect(panel).toBeVisible();
  const box = (await panel.boundingBox())!;
  expect(box.x + box.width).toBeLessThanOrEqual(FOLD.width);
  expect(Math.abs(box.y + box.height / 2 - over[1]), 'beside the row, not a bottom sheet').toBeLessThan(120);
  await shot(page, 'tool-panel');
  await finger.move(over, await centre(panel.locator('[data-zone="__replace__"]')));
  await finger.up();
  await expect(page).toHaveURL(/tools/);
  const inputs = page.locator('[data-drop-zone="media-picker-image"]');
  await expect(inputs.getByText('1/3')).toBeVisible({ timeout: 15000 });

  // A finished result goes straight back in as another input. (Dropped on an
  // existing picture it would replace that one, as with a mouse.)
  await promptInput(page).fill(`touch drag ${Date.now()}`);
  await page.locator('#compact-header-actions').getByTestId('tool-run-button').tap();
  const [result] = await waitForGeneratedMedia(page, { toolId: TEST_I2I_TOOL_ID });
  expect(result.id).toBeTruthy();
  const tile = await centre(page.locator('.job-tile [data-touch-drag]').first());
  await finger.down(tile);
  await page.waitForTimeout(HOLD_MS);
  await finger.move(tile, await centre(inputs.getByText('1/3')));
  await expect(ghostOf(page)).toBeVisible();
  await shot(page, 'result-to-input');
  await finger.up();
  await expect(inputs.getByText('2/3')).toBeVisible();
});

test('a chat image drags into the message', async ({ page, context }) => {
  const items = await upload(page, 6);
  const rows = items.map((item, id) => ({ id, input: { type: 'output_only' }, output: { status: 'complete', media_id: item.media } }));
  const chat = await createChat(page, 'Touch drag');
  await apiJSON<any>(page, `/api/chats/${chat.id}/items`, {
    method: 'POST', data: { item_type: 'media_display', item_metadata: JSON.stringify({ display_data: { title: 'Directions', rows } }) },
  } as any);
  await page.goto(`/chat/${chat.id}`);
  const finger = new Finger(await context.newCDPSession(page));
  const hero = await centre(page.getByTestId('media-collection').locator('[data-tile="0"]'));
  await finger.down(hero);
  await page.waitForTimeout(HOLD_MS);
  const composer = await centre(page.getByPlaceholder('Type a message...'));
  await finger.move(hero, composer);
  await expect(ghostOf(page)).toBeVisible();
  await shot(page, 'chat');
  await finger.up();
  await expect(page.locator('.chat-attachments > div')).toHaveCount(1);

  // Picked images leave together, for any target: the sidebar reads media ids.
  await finger.down(hero);
  await page.waitForTimeout(HOLD_MS);
  await finger.up();
  await page.getByTestId('menu-select').tap();
  await page.getByTestId('media-collection').locator('[data-tile="1"]').tap();
  await expect(page.getByTestId('media-selection-bar')).toContainText('2 selected');
  await page.evaluate(() => window.addEventListener('dragover', e => {
    (window as any).carried = e.dataTransfer!.getData('application/x-media-ids');
  }, true));
  await finger.down(hero);
  await page.waitForTimeout(HOLD_MS);
  await finger.move(hero, [hero[0] + 30, hero[1] + 60]);
  await expect.poll(() => page.evaluate(() => JSON.parse((window as any).carried || '[]'))).toEqual([items[0].media, items[1].media]);
  await finger.up();
});
