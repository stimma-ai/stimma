import type { Page } from '@playwright/test';
import { expect, test } from '../helpers/testbed';
import { openPromptToolById, promptInput, toolRunButton, TEST_T2I_TOOL_ID } from '../helpers/app';

const ORIGINAL = 'a fox in a snowy forest at dawn';

// At rest the agent is a button floating over the controls; it opens into a bar.
async function openAgent(page: Page) {
  const capsule = page.getByRole('button', { name: 'Ask for a change' });
  if (await capsule.isVisible()) await capsule.click();
}

async function runAndOpenRemix(page: Page) {
  const [submitted] = await Promise.all([
    page.waitForResponse(response => new URL(response.url()).pathname === '/api/generate/submit'
      && response.request().method() === 'POST'),
    toolRunButton(page).click(),
  ]);
  expect(submitted.ok()).toBe(true);
  const { job_id: jobId } = await submitted.json();
  await expect(page.getByRole('img', { name: `Generated image ${jobId}`, exact: true })).toBeVisible({ timeout: 30000 });
  await page.getByTitle("Remix: load this image's settings", { exact: true }).click();
}

// The assistant's conversation is the tab's chat on the server. These tests
// stand in for the server's side of it: messages are recorded (their turns
// never run), ends are recorded. What runs in a turn, and that a turn's late
// tool calls do nothing after a start-over, is covered by the composable's
// unit tests.
async function recordAssistant(page: Page) {
  const calls: { url: string; body: any }[] = [];
  await page.route('**/api/prompt/assistant/messages', async (route) => {
    calls.push({ url: 'messages', body: route.request().postDataJSON() });
    await route.fulfill({ json: { chat_id: 900001, item_id: calls.length } });
  });
  await page.route('**/api/prompt/assistant/end', async (route) => {
    calls.push({ url: 'end', body: route.request().postDataJSON() });
    await route.fulfill({ json: { ended: true } });
  });
  const messages = () => calls.filter((c) => c.url === 'messages');
  const ends = () => calls.filter((c) => c.url === 'end');
  return { calls, messages, ends };
}

test.describe('tool agent after a remix', () => {
  test('Use Exact Prompt leaves the agent nothing but the text on screen', async ({ page }) => {
    const { calls, messages, ends } = await recordAssistant(page);
    const agentInput = page.locator('#agent-dock textarea').last();
    const ask = async (text: string) => {
      const before = messages().length;
      await openAgent(page);
      await agentInput.fill(text);
      await agentInput.press('Enter');
      await expect.poll(() => messages().length).toBe(before + 1);
    };

    await openPromptToolById(page, TEST_T2I_TOOL_ID);

    // The conversation so far is about the short prompt.
    await promptInput(page).fill(ORIGINAL);
    await expect(promptInput(page)).toHaveText(ORIGINAL);
    await ask('write the prompt');
    expect(messages()[0].body.state_context.prompt).toBe(ORIGINAL);
    // Fluent writes the prompt by default, so the run renders something other than what was typed.
    expect(messages()[0].body.state_context.prompt_options.mode).toBe('vary');

    await runAndOpenRemix(page);
    await page.getByRole('button', { name: 'Use Exact Prompt' }).click();
    await expect(promptInput(page)).not.toHaveText(ORIGINAL);
    const rendered = await promptInput(page).innerText();

    // The remix ends the conversation that spelled out the short prompt...
    await expect.poll(() => ends().length).toBe(1);
    const scopeKey = messages()[0].body.scope_key;
    expect(ends()[0].body).toEqual({ scope_key: scopeKey });

    // ...so the next message opens a new one that carries only what's on screen.
    const firstAfter = calls.length;
    await ask('change the fox to a lynx');
    const after = calls.slice(firstAfter);
    expect(JSON.stringify(after)).not.toContain(ORIGINAL);
    const next = messages().at(-1)!.body;
    expect(next.scope_key).toBe(scopeKey);
    expect(next.state_context.prompt).toBe(rendered);
    expect(next.state_context.prompt_options.mode).toBe('direct');
  });

  test('a remix during an agent run ends that run', async ({ page }) => {
    const { messages, ends } = await recordAssistant(page);

    await openPromptToolById(page, TEST_T2I_TOOL_ID);
    await promptInput(page).fill(ORIGINAL);
    await expect(promptInput(page)).toHaveText(ORIGINAL);
    await runAndOpenRemix(page);
    await expect(page.getByRole('button', { name: 'Use Exact Prompt' })).toBeVisible();

    const agentInput = page.locator('#agent-dock textarea').last();
    await openAgent(page);
    await agentInput.fill('change the fox to a lynx');
    await agentInput.press('Enter');
    await expect.poll(() => messages().length).toBe(1);
    // The turn is running (nothing ends it here): the send button offers Stop.
    await expect(page.locator('#agent-dock').getByTitle('Stop')).toBeVisible();

    await page.getByRole('button', { name: 'Use Exact Prompt' }).click();
    await expect(promptInput(page)).not.toHaveText(ORIGINAL);
    const rendered = await promptInput(page).innerText();
    await expect.poll(() => ends().length).toBe(1);
    await expect(page.locator('#agent-dock').getByTitle('Stop')).toHaveCount(0);
    await expect(promptInput(page)).toHaveText(rendered);
    expect(messages().length).toBe(1);
  });
});
