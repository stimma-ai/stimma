import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { build } from 'vite'
import { chromium, expect } from '@playwright/test'
import config from '../vite.config.js'

const base = config({})
const built = await build({ ...base, configFile: false, logLevel: 'error',
  root: fileURLToPath(new URL('..', import.meta.url)),
  define: { ...base.define, 'process.env.NODE_ENV': '"production"' },
  build: { write: false, minify: false, lib: { entry: fileURLToPath(new URL('./fixtures/modelSlots.ts', import.meta.url)), name: 'ModelSlotsTest', formats: ['iife'] } },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)

const OPUS = 'claude-plan:claude-opus-9-1'
const HAIKU = 'claude-plan:claude-haiku-9-0'
const CLOUD = 'stimma:minimax-m3'
const plan = (slug, name) => ({ slug, name, source: 'provider', provider_id: 'claude-plan', provider_name: 'Claude', provider_kind: 'claude', available: true, status: 'available', reasoning: { levels: ['low', 'medium', 'high'], default: 'medium' } })
const block = (model, effort = 'medium') => ({ model, effort, levels: ['low', 'medium', 'high'] })

/** A backend with a Claude plan connected and, when kept, Stimma Cloud chat models. */
async function boot(t, section, { cloudChat = false } = {}) {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  const state = { cloudChat, agentPatches: [], cloudPuts: [], modelReads: 0 }
  const available = () => {
    const models = [plan(OPUS, 'Opus 9.1'), plan(HAIKU, 'Haiku 9')]
    if (state.cloudChat) models.push({ slug: CLOUD, name: 'MiniMax M3', source: 'stimma_cloud', provider_id: 'stimma', provider_name: 'Stimma', available: true, status: 'available', legacy: true })
    const entry = (model, effort) => ({ profile: 'auto', project: null, resolved: block(model, effort), auto: block(model, effort), inherited: block(model, effort) })
    const agent = entry(OPUS)
    const fast = entry(HAIKU, 'low')
    return {
      models: [{ slug: 'auto', source: 'auto', name: 'Auto: Opus 9.1', available: true, resolved_slug: OPUS }, ...models],
      global_default: 'auto',
      role_defaults: { chat: agent, flow: agent, quick_task: fast, tool_assistant: fast, agent, fast },
      llm_configured: true,
    }
  }
  await page.route('**/*', async route => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    const method = request.method()
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div>' })
    if (path.endsWith('/auth/status')) return route.fulfill({ json: { authenticated: true, user: { email: 'person@example.com' } } })
    if (path.endsWith('/models/available')) {
      state.modelReads += 1
      return route.fulfill({ json: available() })
    }
    if (path.endsWith('/settings/agent') && method === 'PATCH') {
      state.agentPatches.push(request.postDataJSON())
      return route.fulfill({ json: {} })
    }
    if (path.endsWith('/settings/agent')) {
      return route.fulfill({ json: { additional_instructions: '', memory: '', tool_config: { allowed_tools: [], denied_tools: [] }, models: { agent: { model: 'auto', effort: null }, fast: { model: 'auto', effort: null } } } })
    }
    if (path.endsWith('/settings/cloud-chat-models') && method === 'PUT') {
      state.cloudPuts.push(request.postDataJSON())
      state.cloudChat = request.postDataJSON().enabled
      return route.fulfill({ json: { enabled: state.cloudChat } })
    }
    if (path.endsWith('/settings/cloud-chat-models')) return route.fulfill({ json: { enabled: state.cloudChat } })
    if (path.endsWith('/providers/tools')) return route.fulfill({ json: [] })
    return route.fulfill({ json: {} })
  })
  await page.goto('http://model-slots.test/')
  for (const asset of output.filter(item => item.type === 'asset' && item.fileName.endsWith('.css'))) await page.addStyleTag({ content: String(asset.source) })
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  await page.evaluate(name => window.modelSlotsTest.start(name), section)
  return { page, state }
}

test('Agent settings show two model rows, Agent and Fast, each on its own default', async t => {
  const { page } = await boot(t, 'agent')
  const rows = page.locator('[data-model-slot]')
  await expect(rows).toHaveCount(2)
  const agent = page.locator('[data-model-slot="agent"]')
  const fast = page.locator('[data-model-slot="fast"]')
  await expect(agent).toContainText('Agent')
  await expect(agent).toContainText('Chats and longer tasks.')
  await expect(agent).toContainText('Opus 9.1')
  await expect(fast).toContainText('Fast')
  await expect(fast).toContainText('Tool screen, Fluent, and quick tasks.')
  await expect(fast).toContainText('Haiku 9')
  // Agent keeps the effort picker; Fast is Stimma-managed with only the model picker.
  await expect(agent.getByRole('button')).toHaveCount(2)
  await expect(fast.getByRole('button')).toHaveCount(1)
  for (const gone of ['Quick Tasks', 'Tool Screen', 'New Chats', 'Flows']) {
    await expect(page.getByText(gone, { exact: true })).toHaveCount(0)
  }
})

test('picking a Fast model saves only the Fast slot', async t => {
  const { page, state } = await boot(t, 'agent')
  await page.locator('[data-model-slot="fast"]').getByRole('button').first().click()
  await page.getByRole('listbox').locator('[data-dropdown-more]').click()
  await page.getByRole('option', { name: /Opus 9\.1/ }).last().click()
  await expect.poll(() => state.agentPatches.length).toBe(1)
  expect(state.agentPatches[0]).toEqual({ models: { fast: { model: OPUS, effort: null } } })
})

test('Stimma Cloud chat models are absent until kept, then listed last and tagged Legacy', async t => {
  const off = await boot(t, 'agent')
  await off.page.locator('[data-model-slot="agent"]').getByRole('button').first().click()
  await expect(off.page.getByRole('option', { name: /MiniMax/ })).toHaveCount(0)

  const on = await boot(t, 'agent', { cloudChat: true })
  await on.page.locator('[data-model-slot="agent"]').getByRole('button').first().click()
  const options = on.page.getByRole('option')
  await expect(options.last()).toContainText('MiniMax M3')
  await expect(options.last()).toContainText('Legacy')
})

test('the Stimma account page offers the Legacy setting, off by default, and turning it on reloads the models', async t => {
  const { page, state } = await boot(t, 'account')
  const setting = page.locator('[data-cloud-chat-setting]')
  await expect(setting).toContainText('Stimma Cloud chat models')
  await expect(setting).toContainText('Legacy')
  await expect(setting).toContainText('For chat, connecting your own AI plan usually costs much less.')
  const toggle = setting.getByRole('switch', { name: 'Stimma Cloud chat models' })
  await expect(toggle).toHaveAttribute('aria-checked', 'false')
  const reads = state.modelReads
  await toggle.click()
  await expect(toggle).toHaveAttribute('aria-checked', 'true')
  expect(state.cloudPuts).toEqual([{ enabled: true }])
  await expect.poll(() => state.modelReads).toBeGreaterThan(reads)

  await setting.getByRole('button', { name: 'Connect your AI' }).click()
  expect(await page.evaluate(() => window.modelSlotsTest.navigated)).toEqual(['ai-services'])
})

test('a profile that kept Stimma Cloud chat sees the setting on', async t => {
  const { page } = await boot(t, 'account', { cloudChat: true })
  await expect(page.locator('[data-cloud-chat-setting]').getByRole('switch')).toHaveAttribute('aria-checked', 'true')
})
