import { expect, test } from '../helpers/testbed';
import { openPromptToolById, promptInput, toolRunButton, TEST_T2I_TOOL_ID } from '../helpers/app';

// The prompt writer's model fails at submit time, so no job is queued. The run's
// tile must say so where it was clicked, not vanish.
const MESSAGE = 'The tool assistant rejected the request (HTTP 500). Provider message: a media item exceeds the Vision merged-token limit';

test('a run whose prompt step fails leaves a failed tile with the reason', async ({ page }) => {
  await page.route('**/api/generate/submit', async (route) => {
    // Long enough for the run's tile to be on screen first, like a real model call.
    await new Promise((resolve) => setTimeout(resolve, 800));
    await route.fulfill({
      status: 502,
      json: { detail: { code: 'llm_provider_error', message: MESSAGE, upstream_status: 500 } },
    });
  });

  await openPromptToolById(page, TEST_T2I_TOOL_ID);
  await promptInput(page).fill('a fox in a snowy forest at dawn');
  await toolRunButton(page).click();

  const failedTile = page.locator('.jobs-tile').filter({ hasText: 'Vision merged-token limit' });
  await expect(failedTile).toBeVisible({ timeout: 15000 });

  // It holds the whole reason, has no job to retry, and dismisses like any failure.
  await failedTile.click();
  await expect(page.getByText(MESSAGE).last()).toBeVisible();
  await expect(page.getByRole('button', { name: 'Retry' })).toHaveCount(0);
  await page.getByRole('button', { name: 'Dismiss' }).last().click();
  await expect(failedTile).toHaveCount(0);
});
