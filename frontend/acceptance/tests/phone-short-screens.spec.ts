import { expect, test } from '../helpers/testbed';
import { apiJSON, TEST_T2I_TOOL_ID } from '../helpers/app';
import { settleAnyViewport } from '../helpers/viewport';
import type { Page } from '@playwright/test';

/**
 * Short screens with the keyboard up (DESIGN.md §1.11, "Short screens").
 *
 * The phone shells shrink the whole web view for the keyboard, so each case
 * really resizes the window; a fake that only shrinks visualViewport misses
 * what people see. Sizes are an iPhone Duo's web view, open and closed: the
 * tightest screens the app runs on.
 */
const SCREENS = {
  open: { width: 867, height: 635, keyboard: 370, band: 'wide' },
  closed: { width: 466, height: 585, keyboard: 300, band: 'narrow' },
} as const;
type Screen = (typeof SCREENS)[keyof typeof SCREENS];

const TEXT_FIELDS = 'textarea, [contenteditable="true"], input:not([type]), input[type="text"], input[type="search"], input[type="number"]';
const ROUTES = ['/home', '/search?q=test', '/skills', `/tools/${TEST_T2I_TOOL_ID}`];

async function openAt(page: Page, screen: Screen, route: string) {
  await page.setViewportSize({ width: screen.width, height: screen.height });
  await page.goto(`${route}${route.includes('?') ? '&' : '?'}viewport=compact&pointer=coarse&width=${screen.band}`);
  await settleAnyViewport(page);
}

async function keyboard(page: Page, screen: Screen, up: boolean) {
  await page.setViewportSize({ width: screen.width, height: up ? screen.keyboard : screen.height });
  const html = page.locator('html');
  if (up) await expect(html).toHaveAttribute('data-keyboard', '');
  else await expect(html).not.toHaveAttribute('data-keyboard', '');
  // The shell's slide.
  await page.waitForTimeout(300);
}

/** The first line of the focused field is on screen, with nothing on top of it. */
async function expectFieldInView(page: Page, label: string) {
  await expect.poll(() => page.evaluate(() => {
    const field = document.activeElement as HTMLElement;
    const box = field.getBoundingClientRect();
    const line = Math.min(box.height, 24);
    if (box.top < 0 || box.top + line > window.innerHeight) return `at ${Math.round(box.top)} of ${window.innerHeight}`;
    const hit = document.elementFromPoint(box.left + box.width / 2, box.top + line / 2);
    return hit && (field.contains(hit) || hit.contains(field)) ? 'in view' : 'covered';
  }), { message: label }).toBe('in view');
}

for (const [name, screen] of Object.entries(SCREENS)) {
  test.describe(`foldable ${name}, keyboard up`, () => {
    for (const route of ROUTES) {
      test(`${route} keeps every field in view`, async ({ page }) => {
        await openAt(page, screen, route);
        const fields = page.locator(TEXT_FIELDS).filter({ visible: true });
        await expect(fields.first()).toBeAttached();
        const count = Math.min(await fields.count(), 4);
        for (let i = 0; i < count; i++) {
          await fields.nth(i).evaluate((el: HTMLElement) => el.focus());
          await keyboard(page, screen, true);
          await expectFieldInView(page, `${route} field ${i + 1}`);
          await page.evaluate(() => (document.activeElement as HTMLElement).blur());
          await keyboard(page, screen, false);
        }
      });
    }

    test('a chat with a lot running still shows the conversation, and lets go of the keyboard', async ({ page }) => {
      await page.route('**/api/chats/*/background', route => route.fulfill({ json: {
        tasks: Array.from({ length: 10 }, (_, i) => ({
          id: `task-${i}`, label: '', state: 'running', items: [{ kind: 'video' }],
          counts: { done: 2, failed: 0, cancelled: 0, generating: 1, queued: 0, preparing: 0, waiting: 0 },
        })),
      } }));
      await page.route('**/api/chats/*/timers', route => route.fulfill({ json: {
        timers: [{ id: 'timer', note: 'Keep going', repeats: true, every_minutes: 20, state: 'scheduled' }],
      } }));
      await openAt(page, screen, '/home');
      const chat = await apiJSON<{ id: number }>(page, '/api/chats', { method: 'POST', data: {} } as any);
      await openAt(page, screen, `/chat/${chat.id}`);

      const transcript = page.locator('[data-chat-scroller]');
      const strip = page.locator('[data-chat-activity]');
      const composer = page.locator('[data-composer-shell]');
      const field = composer.locator('textarea');
      await expect(strip).toContainText('10 jobs running');
      expect((await strip.boundingBox())!.height).toBeLessThanOrEqual(96);
      expect((await transcript.boundingBox())!.height).toBeGreaterThan(200);

      // Everything is still reachable.
      await page.locator('[data-chat-activity-more]').tap();
      await expect(page.getByRole('dialog').getByRole('button', { name: 'Stop' })).toHaveCount(10);
      await page.keyboard.press('Escape');
      await expect(page.getByRole('dialog')).toHaveCount(0);

      // A long message leaves room for the conversation above it.
      await field.tap();
      await field.fill(Array.from({ length: 14 }, (_, i) => `Line ${i}`).join('\n'));
      await keyboard(page, screen, true);
      await expectFieldInView(page, 'chat composer');
      const box = (await composer.boundingBox())!;
      expect(box.y + box.height).toBeLessThanOrEqual(screen.keyboard);
      expect((await transcript.boundingBox())!.height).toBeGreaterThan(40);

      // A tap on the conversation puts the keyboard away.
      const top = (await transcript.boundingBox())!;
      await page.touchscreen.tap(top.x + top.width - 6, top.y + 12);
      await expect(field).not.toBeFocused();
    });
  });
}
