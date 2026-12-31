import { type Page } from '@playwright/test';
import { expect, test } from '../helpers/testbed';
import { apiJSON, createChat, generateMedia, getMedia, TEST_I2I_TOOL_ID, waitForShell } from '../helpers/app';

// The image being edited, taken out of the editor: dragged by the thumbnail in
// its header, or sent from the menu beside Save. Either way it goes as the
// canvas shows it, edits not saved yet included.

type Item = { asset_id: number; media_id: number; width: number; height: number };

const thumbnail = (page: Page) => page.getByTestId('editor-thumbnail');
const attached = (page: Page) => page.locator('.chat-attachments > div');
const current = (page: Page, assetId: number) => apiJSON<Item>(page, `/api/assets/item/${assetId}/browser`);

/** Move between screens inside the running app, so open editors stay open. */
async function visit(page: Page, path: string) {
  await page.evaluate((to) => {
    history.pushState({}, '', to);
    dispatchEvent(new PopStateEvent('popstate', { state: {} }));
  }, path);
}

async function cropTo(page: Page, aspect: string) {
  const preset = page.getByRole('button', { name: aspect, exact: true });
  const remembered = await preset.waitFor({ timeout: 2000 }).then(() => true, () => false);
  if (!remembered) await page.getByRole('button', { name: 'Crop', exact: true }).click();
  await preset.click();
  await expect(page.getByLabel('Unsaved edits')).toBeVisible();
}

/** An image open in the editor, and its original Media. `beside` is a screen left open in the sidebar. */
async function openEditor(page: Page, name: string, beside?: string) {
  await page.goto('/browse');
  await waitForShell(page);
  const source = await generateMedia(page, `acceptance ${name} ${Date.now()}`);
  const { asset_id: assetId } = await apiJSON<Item>(page, `/api/media/${source.id}`);
  if (beside) {
    await visit(page, beside);
    await expect(page.locator('[data-drop-zone="media-picker-image"], [placeholder="Type a message..."]').first()).toBeVisible();
  }
  await visit(page, `/edit-image/${assetId}`);
  await expect(thumbnail(page).locator('img')).toBeVisible();
  return { assetId, original: source.id };
}

/** Drag the thumbnail with the mouse onto something in the sidebar, which steps in for the drag. */
async function dragTo(page: Page, name: string) {
  const from = (await thumbnail(page).boundingBox())!;
  await page.mouse.move(from.x + from.width / 2, from.y + from.height / 2);
  await page.mouse.down();
  await page.mouse.move(from.x + 40, from.y + 60, { steps: 5 });
  const target = page.locator('.navigation-sidebar').getByText(name, { exact: true }).first();
  // It slides in: aim once it has stopped.
  let x = NaN;
  await expect.poll(async () => {
    const before = x;
    x = (await target.boundingBox())?.x ?? NaN;
    return x > 0 && x === before;
  }).toBe(true);
  const to = (await target.boundingBox())!;
  await page.mouse.move(to.x + 20, to.y + to.height / 2, { steps: 8 });
  await page.mouse.move(to.x + 24, to.y + to.height / 2, { steps: 2 });
  await page.mouse.up();
}

async function ratio(page: Page, mediaId: number) {
  const { width, height } = await getMedia(page, mediaId);
  return Math.round((width! / height!) * 10) / 10;
}

const attachedMedia = (page: Page) => attached(page).locator('img').evaluateAll(
  images => images.map(image => Number(/\/media\/(\d+)\//.exec((image as HTMLImageElement).src)?.[1])),
);

test('the thumbnail drags the edited picture into a chat, and it survives further edits', async ({ page }) => {
  await page.goto('/browse');
  await waitForShell(page);
  const chat = await createChat(page, 'Drag target');
  const { assetId, original } = await openEditor(page, 'drag to chat', `/chat/${chat.id}`);
  await cropTo(page, '16:9');
  await dragTo(page, 'Drag target');

  await expect(page).toHaveURL(new RegExp(`/chat/${chat.id}`));
  await expect(attached(page)).toHaveCount(1);
  const [dropped] = await attachedMedia(page);
  expect(dropped).not.toBe(original);
  expect(await ratio(page, dropped)).toBe(1.8);
  expect((await current(page, assetId)).media_id).toBe(dropped);

  // The autosave it dropped is replaced by the next one: the message keeps a live picture.
  await visit(page, `/edit-image/${assetId}`);
  await expect(thumbnail(page)).toBeVisible();
  await cropTo(page, '9:16');
  await visit(page, `/chat/${chat.id}`);
  await expect.poll(async () => (await attachedMedia(page))[0]).not.toBe(dropped);
  await expect(attached(page)).toHaveCount(1);
  expect((await attachedMedia(page))[0]).toBe((await current(page, assetId)).media_id);
});

test('the thumbnail drags the edited picture into a tool', async ({ page }) => {
  await page.goto('/browse');
  await waitForShell(page);
  const tools = await apiJSON<{ full_tool_id: string; name: string }[]>(page, '/api/tools/providers/tools');
  const tool = tools.find(candidate => candidate.full_tool_id === TEST_I2I_TOOL_ID)!;

  const { original } = await openEditor(page, 'drag to tool', `/tools/${TEST_I2I_TOOL_ID}`);
  await cropTo(page, '16:9');
  await dragTo(page, tool.name);

  const input = page.locator('[data-drop-zone="media-picker-image"] img[alt="image 1"]');
  await expect(input).toBeVisible();
  const id = Number(/\/media\/(\d+)\//.exec((await input.getAttribute('src'))!)?.[1]);
  expect(id).not.toBe(original);
  expect(await ratio(page, id)).toBe(1.8);
});

test('the menu beside Save acts on the edited picture', async ({ page }) => {
  const { assetId, original } = await openEditor(page, 'menu');
  await cropTo(page, '16:9');

  await page.getByTestId('editor-asset-menu').click();
  const menu = page.locator('[data-context-menu]');
  await expect(menu.getByText('Collections', { exact: true })).toBeVisible();
  await expect(menu.getByText('Edit', { exact: true })).toHaveCount(0);
  // Opening the menu saves nothing.
  expect((await current(page, assetId)).media_id).toBe(original);
  await menu.getByText('Chats', { exact: true }).click();
  await page.getByRole('button', { name: 'New chat', exact: true }).last().click();

  await expect(page).toHaveURL(/\/chat\/\d+/);
  await expect(attached(page)).toHaveCount(1);
  expect(await ratio(page, (await attachedMedia(page))[0])).toBe(1.8);

  // The crop went out as an autosave, so it can still be taken back.
  await visit(page, `/edit-image/${assetId}`);
  await page.getByRole('button', { name: 'Revert', exact: true }).click();
  await page.getByRole('button', { name: 'Revert', exact: true }).last().click();
  await expect.poll(async () => (await current(page, assetId)).media_id).toBe(original);
});

test('moving the image to the trash from its editor closes the editor', async ({ page }) => {
  const { assetId } = await openEditor(page, 'trash');
  await page.getByTestId('editor-asset-menu').click();
  await page.locator('[data-context-menu]').getByText(/trash/i).click();
  await expect(page).not.toHaveURL(/edit-image/);
  await expect(page.locator(`.navigation-sidebar [data-asset-id="${assetId}"]`)).toHaveCount(0);
});

test('after Save as new asset, a drag still takes what the canvas shows', async ({ page }) => {
  await page.goto('/browse');
  await waitForShell(page);
  const chat = await createChat(page, 'Copy target');
  const { assetId, original } = await openEditor(page, 'save as new', `/chat/${chat.id}`);
  await cropTo(page, '16:9');
  await page.getByRole('button', { name: 'More save options' }).click();
  await page.getByRole('button', { name: 'Save as new asset', exact: true }).click();
  await expect(page.getByLabel('Unsaved edits')).toHaveCount(0);
  await dragTo(page, 'Copy target');

  await expect(attached(page)).toHaveCount(1);
  expect(await ratio(page, (await attachedMedia(page))[0])).toBe(1.8);
  // The image being edited stays as it was.
  expect((await current(page, assetId)).media_id).toBe(original);
});
