import { expect, test } from '../helpers/testbed'
import { waitForShell } from '../helpers/app'

test('a personal skill keeps nested edits and its conversation across files', async ({ page }) => {
  await page.addLocatorHandler(page.getByTestId('readiness-dismiss'), async dismiss => { await dismiss.click() })
  await page.goto('/browse')
  await waitForShell(page)
  const button = (name: string) => page.getByRole('button', { name, exact: true })
  await page.getByTestId('sidebar-skills').click()
  await button('New skill').click()
  await button('Add file or folder').click()
  await page.getByText('New file', { exact: true }).click()
  await page.getByPlaceholder('references/notes.md').fill('lib/proof.py')
  await button('Create').click()
  await page.locator('.cm-content[contenteditable="true"]').fill('def proof(): return 42')
  await button('Save').click()
  await expect(page.locator('.cm-line')).toContainText('return 42')
  await button('Undo').click()
  await expect(page.locator('.cm-line')).not.toContainText('return 42')
  await button('Redo').click()
  await expect(page.locator('.cm-line')).toContainText('return 42')

  const input = page.getByPlaceholder('Ask about or edit this skill…')
  // Simulate another editor saving between the first turn and its commit.
  let chatId: number | undefined
  await page.route('**/api/skills/conversation', async route => {
    const { key, version } = route.request().postDataJSON()
    const first = await route.fetch()
    chatId = (await first.json()).chat_id
    const edit = await route.fetch({
      url: route.request().url().replace('/conversation', '/edit'),
      postData: { key, version, changes: [{ op: 'mkdir', path: 'concurrent' }] },
    })
    expect(edit.ok()).toBeTruthy()
    await route.fulfill({ status: 409, json: { chat_id: chatId, detail: 'Skill changed elsewhere.' } })
  }, { times: 1 })
  await input.fill('Which file is focused?')
  await button('Send').click()
  await expect(page.getByText('concurrent', { exact: true })).toBeVisible({ timeout: 20000 })
  await expect(input).toHaveValue('Which file is focused?')
  const retry = page.waitForRequest('**/api/skills/conversation')
  await button('Send').click()
  expect(chatId).toBeTruthy()
  expect((await retry).postDataJSON().chat_id).toBe(chatId)
  await expect(input).toHaveValue('', { timeout: 20000 })
  await expect(button('Continue in Chats')).toBeEnabled({ timeout: 20000 })
  await button('SKILL.md').click()
  await expect(page.getByText('Which file is focused?', { exact: true }).last()).toBeVisible()
  await input.fill('What else should I change?')
  await button('Continue in Chats').click()
  await expect(page).toHaveURL(/\/chat\/\d+/)
  await expect(page.getByText('Which file is focused?', { exact: true }).last()).toBeVisible()
  await expect(page.getByPlaceholder('Type a message…').or(page.getByPlaceholder('Type a message...')).first()).toHaveValue('What else should I change?')
  await button('Back to skill').click()
  await expect(button('SKILL.md')).toBeVisible()
})
