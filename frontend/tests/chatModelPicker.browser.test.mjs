import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { build } from 'vite'
import { chromium, expect } from '@playwright/test'
import config from '../vite.config.js'

const base = config({})
const built = await build({ ...base, configFile: false, logLevel: 'error',
  root: fileURLToPath(new URL('..', import.meta.url)),
  define: { ...base.define, 'process.env.NODE_ENV': '"production"' },
  build: { write: false, minify: false, lib: { entry: fileURLToPath(new URL('./fixtures/chatModelPicker.ts', import.meta.url)), name: 'ChatModelPickerTest', formats: ['iife'] } },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)

const route = (slug, source, extra) => ({ slug, source, name: 'GPT-6.1 Sol', model_vendor: 'openai', available: true, status: 'available', ...extra })
const chatgpt = route('chatgpt-1:gpt-6.1-sol', 'provider', { provider_id: 'chatgpt-1', provider_kind: 'chatgpt', provider_name: 'ChatGPT', description: 'via ChatGPT' })
const key = route('openai-1:gpt-6.1-sol', 'provider', { provider_id: 'openai-1', provider_kind: 'openai', provider_name: 'OpenAI', description: 'via OpenAI', collapsed: true, preferred_slug: chatgpt.slug })
const cloud = route('stimma:gpt-6.1-sol', 'stimma_cloud', { cost_tier: '$$$', collapsed: true, preferred_slug: chatgpt.slug })
const local = route('local-1:qwen38', 'provider', { name: 'qwen38', model_vendor: null, provider_id: 'local-1', provider_kind: 'local', provider_name: 'gpu-box:8000' })
const auto = { slug: 'auto', source: 'auto', name: 'Auto: GPT-6.1 Sol', available: true, status: 'available', resolved_slug: chatgpt.slug }
const many = Array.from({ length: 14 }, (_, i) => route(`openrouter-1:model-${i}`, 'provider', { name: `Model ${i}`, provider_id: 'openrouter-1', provider_kind: 'openrouter', provider_name: 'OpenRouter' }))

async function boot(t, { modelSlug = null, roles = {}, catalogFailures = 0, extra = [], roleDefaults = {}, connections = {}, catalogDelayMs = 0 } = {}) {
  let failuresLeft = catalogFailures
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  await page.route('**/*', async route => {
    const path = new URL(route.request().url()).pathname
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div><div id="settings"></div>' })
    if (path.endsWith('/models/available') && failuresLeft > 0) { failuresLeft--; return route.fulfill({ status: 502, json: { detail: 'unavailable' } }) }
    if (path.endsWith('/ai/connections/')) return route.fulfill({ json: { headless: false, connections } })
    if (path.endsWith('/models/available') && catalogDelayMs) await new Promise(resolve => setTimeout(resolve, catalogDelayMs))
    if (path.endsWith('/models/available')) return route.fulfill({ json: { models: [auto, cloud, key, chatgpt, local, ...extra], global_default: 'auto', role_defaults: roleDefaults, cloud_status: 'available', llm_configured: true } })
    return route.fulfill({ json: {} })
  })
  await page.goto('http://chat-model-picker.test/')
  for (const asset of output.filter(item => item.type === 'asset' && item.fileName.endsWith('.css'))) await page.addStyleTag({ content: String(asset.source) })
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  await page.evaluate(([slug, pins]) => { window.pickerTest.modelSlug = slug; window.pickerTest.roles = pins }, [modelSlug, roles])
  return page
}

async function openPicker(t, options) {
  const page = await boot(t, options)
  await page.locator('#app button').click()
  return { page, dialog: page.getByRole('dialog', { name: 'Choose a model' }) }
}

const rows = dialog => dialog.getByRole('button', { name: /GPT-6\.1 Sol/ })
const groupNames = dialog => dialog.locator('[data-model-group] > div:first-child')

test('lists what is connected, one group per connection, local first and Stimma Cloud last', async t => {
  const { dialog } = await openPicker(t)
  await expect(groupNames(dialog)).toHaveText([/gpu-box:8000/, /ChatGPT/, /OpenAI/, /Stimma Cloud\s*Legacy/])
  await expect(rows(dialog)).toHaveCount(3)
  await expect(dialog.getByRole('searchbox')).toHaveCount(0)
})

test('a chat pinned to Stimma Cloud opens showing its check there', async t => {
  const { dialog } = await openPicker(t, { modelSlug: cloud.slug })
  const group = dialog.locator('[data-model-group="stimma_cloud"]')
  await expect(group.locator('svg path[d^="m4.5 12.75"]')).toHaveCount(1)
})

test('search appears once there are many models, and reaches every connection', async t => {
  const { dialog } = await openPicker(t, { extra: many })
  await dialog.getByRole('searchbox').fill('stimma')
  await expect(rows(dialog)).toHaveCount(1)
  await expect(groupNames(dialog)).toHaveText([/Stimma Cloud/])
})

test('the gear opens AI connections', async t => {
  const { page, dialog } = await openPicker(t)
  await page.evaluate(() => window.addEventListener('open-settings', event => { window.openedSettings = event.detail }))
  await dialog.getByRole('button', { name: 'AI connections' }).click()
  await expect.poll(() => page.evaluate(() => window.openedSettings)).toBe('ai-services')
})

test('settings offer one route, plus the one a row is already pinned to', async t => {
  // Agent is the first row.
  const page = await boot(t, { roles: { agent: cloud.slug } })
  await page.locator('#settings button').first().click()
  await expect(page.getByText('Uses Stimma Account credits')).toHaveCount(1)
  await expect(page.getByText('Uses your OpenAI balance')).toHaveCount(0)
})

test('a failed first catalog read retries on its own instead of spinning forever', async t => {
  const page = await boot(t, { catalogFailures: 2 })
  await expect(page.locator('#app button')).toContainText('GPT-6.1 Sol')
  await expect(page.locator('#app button svg.animate-spin')).toHaveCount(0)
})

test('the models this profile runs as Agent and Fast are named in the menu', async t => {
  const resolved = slug => ({ resolved: { model: slug, effort: null, levels: [] } })
  const { dialog } = await openPicker(t, { roleDefaults: { agent: resolved(chatgpt.slug), fast: resolved(local.slug) } })
  await expect(dialog.locator('[data-model-group="chatgpt"] [data-slot-tag]')).toHaveText(['Agent'])
  await expect(dialog.locator('[data-model-group^="local:"] [data-slot-tag]')).toHaveText(['Fast'])
  await expect(dialog.locator('[data-slot-tag]')).toHaveCount(2)
})

const USAGE_PAGE = 'https://chatgpt.com/settings/usage'
const chatgptConnected = { chatgpt: { kind: 'chatgpt', state: 'connected', program: null, account: 'someone@example.com', plan: 'Plus', limit: null, error: null, manage_usage_url: USAGE_PAGE } }

test('a chat on a ChatGPT plan says so, with Manage usage opening the plan\'s usage page', async t => {
  const { page, dialog } = await openPicker(t, { modelSlug: chatgpt.slug, connections: chatgptConnected })
  await page.evaluate(() => { window.opened = []; window.open = url => { window.opened.push(url); return null } })
  const line = dialog.getByTestId('chatgpt-plan-usage')
  await expect(line).toContainText('Using ChatGPT plan')
  await line.getByRole('button', { name: 'Manage usage' }).click()
  await expect.poll(() => page.evaluate(() => window.opened)).toEqual([USAGE_PAGE])
  await expect(dialog).toHaveCount(0)
})

test('automatic resolving to a ChatGPT plan model says so too', async t => {
  const { dialog } = await openPicker(t, { connections: chatgptConnected })
  await expect(dialog.getByTestId('chatgpt-plan-usage')).toContainText('Using ChatGPT plan')
})

test('other models show no ChatGPT plan line', async t => {
  for (const slug of [local.slug, key.slug]) {
    const { dialog } = await openPicker(t, { modelSlug: slug, connections: chatgptConnected })
    await expect(dialog.getByRole('button', { name: 'AI connections' })).toBeVisible()
    await expect(dialog.getByTestId('chatgpt-plan-usage')).toHaveCount(0)
  }
})

test('Fast role prioritizes small subscription models above the cut and uses consistent limits wording', async t => {
  const claudeOpus = route('claude-plan:claude-opus-5-5', 'provider', {
    name: 'Opus 5.5', model_vendor: 'anthropic', provider_id: 'claude-plan', provider_kind: 'claude', provider_name: 'Claude',
    series: 'opus', default_for: ['agent'],
  })
  const claudeHaiku = route('claude-plan:claude-haiku-5-5', 'provider', {
    name: 'Haiku 5.5', model_vendor: 'anthropic', provider_id: 'claude-plan', provider_kind: 'claude', provider_name: 'Claude',
    series: 'haiku', default_for: ['fast'],
  })
  const agyNeon = route('antigravity-plan:gemini-4-neon', 'provider', {
    name: 'Gemini 4 Neon', model_vendor: 'google', provider_id: 'antigravity-plan', provider_kind: 'antigravity', provider_name: 'Antigravity',
    series: 'neon', default_for: ['agent'],
  })
  const agyHydrogen = route('antigravity-plan:gemini-4-hydrogen', 'provider', {
    name: 'Gemini 4 Hydrogen', model_vendor: 'google', provider_id: 'antigravity-plan', provider_kind: 'antigravity', provider_name: 'Antigravity',
    series: 'hydrogen', default_for: ['fast'],
  })
  const gptLuna = route('chatgpt-1:gpt-6-luna', 'provider', {
    name: 'GPT-6-Luna', model_vendor: 'openai', provider_id: 'chatgpt-1', provider_kind: 'chatgpt', provider_name: 'ChatGPT',
    series: 'luna', default_for: ['fast'],
  })
  const page = await boot(t, {
    extra: [claudeOpus, claudeHaiku, agyNeon, agyHydrogen, gptLuna],
    roleDefaults: {
      agent: { auto: { model: claudeOpus.slug, effort: null, levels: [] }, resolved: { model: claudeOpus.slug, effort: null, levels: [] } },
      fast: { auto: { model: claudeHaiku.slug, effort: null, levels: [] }, resolved: { model: claudeHaiku.slug, effort: null, levels: [] } },
    },
  })

  // Open Fast dropdown (second row).
  await page.locator('#settings [data-model-slot="fast"] button').first().click()
  const listbox = page.getByRole('listbox')
  await expect(listbox.getByRole('option', { name: /Haiku 5\.5/ })).toHaveCount(2) // Default + Haiku entry
  await expect(listbox.getByRole('option', { name: /Gemini 4 Hydrogen/ })).toHaveCount(1)
  await expect(listbox.getByRole('option', { name: /GPT-6-Luna/ })).toHaveCount(1)
  // Large subscription models sit under the cut initially.
  await expect(listbox.getByRole('option', { name: /Opus 5\.5/ })).toHaveCount(0)
  await expect(listbox.getByRole('option', { name: /Gemini 4 Neon/ })).toHaveCount(0)
  await expect(listbox.getByRole('option', { name: /GPT-6\.1 Sol/ })).toHaveCount(0)
  // Consistent "limits" wording across all 3 external subscription providers.
  await expect(listbox.getByText('Uses your Claude limits').first()).toBeVisible()
  await expect(listbox.getByText('Uses your Antigravity limits')).toBeVisible()
  await expect(listbox.getByText('Uses your ChatGPT limits')).toBeVisible()
  await expect(listbox.getByText(/Uses your (Claude|Antigravity|ChatGPT) balance/)).toHaveCount(0)

  // Expanding "More models" reveals the large subscription models.
  await listbox.locator('[data-dropdown-more]').click()
  await expect(listbox.getByRole('option', { name: /Opus 5\.5/ })).toHaveCount(1)
  await expect(listbox.getByRole('option', { name: /Gemini 4 Neon/ })).toHaveCount(1)
  await expect(listbox.getByRole('option', { name: /GPT-6\.1 Sol/ })).toHaveCount(1)
})

test('the menu opens with the chat model and its Agent tag in view, below the other connections', async t => {
  const longList = Array.from({ length: 30 }, (_, i) => route(`openrouter-1:model-${i}`, 'provider', { name: `Model ${i}`, provider_id: 'openrouter-1', provider_kind: 'openrouter', provider_name: 'OpenRouter' }))
  const last = longList.at(-1)
  const resolved = slug => ({ resolved: { model: slug, effort: null, levels: [] } })
  const { dialog } = await openPicker(t, { extra: longList, modelSlug: last.slug, roleDefaults: { agent: resolved(last.slug) } })
  const row = dialog.locator('[data-selected]')
  await expect(row).toHaveCount(1)
  await expect(row).toContainText('Model 29')
  await expect(row.locator('[data-slot-tag]')).toHaveText(['Agent'])
  await expect(row).toBeInViewport()
})

test('a catalog that arrives after the menu opens still brings the chat model into view', async t => {
  const longList = Array.from({ length: 30 }, (_, i) => route(`openrouter-1:model-${i}`, 'provider', { name: `Model ${i}`, provider_id: 'openrouter-1', provider_kind: 'openrouter', provider_name: 'OpenRouter' }))
  const last = longList.at(-1)
  const { dialog } = await openPicker(t, { extra: longList, modelSlug: last.slug, catalogDelayMs: 1500 })
  const row = dialog.locator('[data-selected]')
  await expect(row).toContainText('Model 29')
  await expect(row).toBeInViewport()
})
