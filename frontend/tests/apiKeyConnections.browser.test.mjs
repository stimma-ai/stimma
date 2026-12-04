import assert from 'node:assert/strict'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { build } from 'vite'
import { chromium, expect } from '@playwright/test'
import config from '../vite.config.js'

// The "Use an API key" pages against a fake backend: every switch saves at
// once, and what is on shows on the way back.
const base = config({})
const built = await build({ ...base, configFile: false, logLevel: 'error',
  root: fileURLToPath(new URL('..', import.meta.url)),
  define: { ...base.define, 'process.env.NODE_ENV': '"production"' },
  build: { write: false, minify: false, lib: { entry: fileURLToPath(new URL('./fixtures/apiKeyConnections.ts', import.meta.url)), name: 'ApiKeyConnectionsTest', formats: ['iife'] } },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)

const OPENROUTER_CATALOG = Array.from({ length: 20 }, (_, i) => ({ id: `vendor/model-${i}`, name: `Model ${i}`, context_length: 128000 }))

function fakeBackend({ failProfile = false } = {}) {
  const state = { providers: [], patches: [], profiles: 0 }
  const model = (providerId, id, name, extra = {}) => ({
    id: `${providerId}:${id}`, model_id: id, name, enabled: true, served: true, max_context_tokens: 128000,
    reasoning: { mode: 'none', levels: ['off'], default: 'off', quick_task: 'off', control: 'none' },
    content_policy_enabled: true, extra_body: {}, extra_system_prompt: '', last_test_results: {}, ...extra,
  })
  async function handle(route) {
    const request = route.request()
    const url = new URL(request.url())
    const path = url.pathname.replace(/^\/api/, '')
    const method = request.method()
    const body = request.postData() ? JSON.parse(request.postData()) : null
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div>' })
    if (path === '/models/providers' && method === 'GET') return route.fulfill({ json: { providers: state.providers } })
    if (path === '/models/providers' && method === 'POST') {
      const id = `${body.kind}-1`
      const models = body.kind === 'openai'
        ? [model(id, 'gpt-a', 'GPT A'), model(id, 'gpt-b', 'GPT B')]
        : []
      const provider = { id, kind: body.kind, name: body.kind, base_url: 'https://example.test/v1', enabled: true, api_key_set: true, last_test_passed: true, models }
      state.providers.push(provider)
      return route.fulfill({ json: provider })
    }
    const match = path.match(/^\/models\/providers\/([^/]+)(\/.*)?$/)
    if (match) {
      const provider = state.providers.find(item => item.id === decodeURIComponent(match[1]))
      const rest = match[2] || ''
      if (rest === '/models') return route.fulfill({ json: { models: OPENROUTER_CATALOG } })
      if (rest === '/models/profile') {
        state.profiles += 1
        if (failProfile) return route.fulfill({ status: 400, json: { detail: 'This model cannot read images.' } })
        return route.fulfill({ json: { model: model(provider.id, body.model_id, body.name, { enabled: false, last_test_passed: true, last_tested_at: new Date().toISOString() }) } })
      }
      if (method === 'PATCH') {
        state.patches.push(body)
        if (body.models) provider.models = body.models
        return route.fulfill({ json: provider })
      }
      if (method === 'DELETE') {
        state.providers = state.providers.filter(item => item !== provider)
        return route.fulfill({ json: { status: 'deleted' } })
      }
    }
    if (path.endsWith('/models/available')) return route.fulfill({ json: { models: [], global_default: 'auto' } })
    return route.fulfill({ json: {} })
  }
  return { state, handle }
}

async function boot(t, options) {
  const backend = fakeBackend(options)
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  page.setDefaultTimeout(10000)
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  t.after(() => assert.deepEqual(errors, []))
  await page.route('**/*', backend.handle)
  await page.goto('http://api-keys.test/')
  for (const asset of output.filter(item => item.type === 'asset' && item.fileName.endsWith('.css'))) await page.addStyleTag({ content: String(asset.source) })
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  return { page, state: backend.state }
}

test('an OpenRouter model turned on is saved, stays on, and shows on the way back', async t => {
  const { page, state } = await boot(t)
  await page.getByTestId('api-key-row-openrouter').click()
  await page.getByTestId('api-key-input').fill('test-key')
  await page.getByTestId('api-key-connect').click()

  // Connected: the key is saved and the models are offered with switches.
  await expect(page.getByText('Connected', { exact: true })).toBeVisible()
  await expect(page.getByText('Turn on the models you want to use. Stimma tests each one first.')).toBeVisible()
  await page.getByTestId('api-key-search').fill('model 7')
  const row = page.getByTestId('api-key-model-vendor/model-7')
  await row.getByRole('switch', { name: 'Model 7' }).click()
  await expect(row.getByText('In model menu')).toBeVisible()
  assert.equal(state.profiles, 1)
  assert.equal(state.patches.length, 1)
  assert.deepEqual(state.patches[0].models.map(m => [m.model_id, m.enabled]), [['vendor/model-7', true]])

  // Back at the list, the service shows what is on.
  await page.getByTestId('connection-back').click()
  const listRow = page.getByTestId('api-key-row-openrouter')
  await expect(listRow).toContainText('Model 7')
  await expect(listRow).toContainText('1 in menu')

  // Reopening shows it on, first, without searching.
  await listRow.click()
  await expect(page.getByTestId('api-key-model-vendor/model-7').getByRole('switch')).toHaveAttribute('aria-checked', 'true')

  // Its settings page is a click away, and back returns to the service.
  await page.getByTestId('api-key-model-vendor/model-7').getByText('Model 7').click()
  await expect(page.getByTestId('api-key-model-page')).toBeVisible()
  await page.getByTestId('connection-back').click()
  await expect(page.getByTestId('api-key-page')).toBeVisible()
})

test('a model that fails its check says why and is not saved', async t => {
  const { page, state } = await boot(t, { failProfile: true })
  await page.getByTestId('api-key-row-openrouter').click()
  await page.getByTestId('api-key-input').fill('test-key')
  await page.getByTestId('api-key-connect').click()
  await page.getByTestId('api-key-search').fill('model 3')
  const row = page.getByTestId('api-key-model-vendor/model-3')
  await row.getByRole('switch').click()
  await expect(row.getByText('This model cannot read images.')).toBeVisible()
  await expect(row.getByRole('switch')).toBeDisabled()
  assert.equal(state.patches.length, 0)
})

test('a curated service is on once its key is saved, and a switch turns a model off', async t => {
  const { page, state } = await boot(t)
  await page.getByTestId('api-key-row-openai').click()
  await page.getByTestId('api-key-input').fill('test-key')
  await page.getByTestId('api-key-connect').click()
  const rowA = page.getByTestId('api-key-model-gpt-a')
  await expect(rowA.getByRole('switch')).toHaveAttribute('aria-checked', 'true')
  await expect(page.getByTestId('api-key-search')).toHaveCount(0)
  await rowA.getByRole('switch').click()
  await expect(rowA.getByRole('switch')).toHaveAttribute('aria-checked', 'false')
  assert.deepEqual(state.patches.at(-1).models.map(m => [m.model_id, m.enabled]), [['gpt-a', false], ['gpt-b', true]])

  // A curated model's page has its prompt settings, no test or remove.
  await page.getByTestId('api-key-model-gpt-b').getByText('GPT B').click()
  await expect(page.getByText('System prompt')).toBeVisible()
  await expect(page.getByText('Test model')).toHaveCount(0)
  await expect(page.getByText('Remove model')).toHaveCount(0)

  await page.getByTestId('connection-back').click()
  await page.getByTestId('connection-back').click()
  await expect(page.getByTestId('api-key-row-openai')).toContainText('1 in menu')
})
