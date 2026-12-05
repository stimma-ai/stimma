import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { build } from 'vite'
import { chromium, expect } from '@playwright/test'
import config from '../vite.config.js'

const base = config({})
const built = await build({ ...base, configFile: false, logLevel: 'error',
  root: fileURLToPath(new URL('..', import.meta.url)),
  define: { ...base.define, 'process.env.NODE_ENV': '"production"' },
  build: { write: false, minify: false, lib: { entry: fileURLToPath(new URL('./fixtures/aiConnections.ts', import.meta.url)), name: 'AIConnectionsTest', formats: ['iife'] } },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)

const signedOut = kind => ({ kind, state: 'signed_out', program: null, account: null, plan: null, limit: null, error: null })
const connected = kind => ({ ...signedOut(kind), state: 'connected', account: 'person@example.com', plan: 'Pro' })
const session = (kind, phase) => ({ kind, id: `${kind}-1`, phase, progress: null, message: null, auth_url: 'https://sign-in.example/', input: null, terminal: false, error: null })

/** A backend where sign-in finishes on the first poll and the plan then reads as connected. */
async function boot(t, { served = [], profileDelayMs = 0, found = [] } = {}) {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  const plans = { claude: signedOut('claude'), chatgpt: signedOut('chatgpt'), antigravity: signedOut('antigravity') }
  // Programs already on this computer, not signed in for Stimma.
  for (const kind of found) plans[kind] = { ...plans[kind], program: { name: kind, source: 'own', version: '1.0.0', update_available: false } }
  const server = { id: 'local-1', kind: 'local', name: 'box:1234', base_url: 'http://box:1234/v1', enabled: true, models: [] }
  const providers = []
  const calls = { profile: [] }
  await page.route('**/*', async route => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    const method = request.method()
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div>' })
    if (path.endsWith('/ai/connections/')) return route.fulfill({ json: { headless: false, connections: plans } })
    let match = path.match(/\/ai\/connections\/(\w+)\/connect$/)
    if (match) return route.fulfill({ json: session(match[1], 'signing_in') })
    match = path.match(/\/ai\/connections\/sessions\/(\w+)-1$/)
    if (match) {
      plans[match[1]] = connected(match[1])
      return route.fulfill({ json: session(match[1], 'done') })
    }
    if (path.endsWith('/models/providers') && method === 'POST') {
      providers.push(server)
      return route.fulfill({ json: server })
    }
    if (path.endsWith('/models/providers')) return route.fulfill({ json: { providers } })
    if (path.endsWith('/models/providers/local-1/models')) return route.fulfill({ json: { models: served } })
    if (path.endsWith('/models/providers/local-1/models/profile')) {
      const body = request.postDataJSON()
      calls.profile.push(body.model_id)
      await new Promise(resolve => setTimeout(resolve, profileDelayMs))
      const results = Object.fromEntries(['text', 'tools', 'vision', 'thinking', 'context'].map(key => [key, { passed: true }]))
      return route.fulfill({ json: { model: { id: `local-1:${body.model_id}`, model_id: body.model_id, name: body.name, enabled: false, max_context_tokens: 32768, reasoning: { mode: 'optional' }, last_tested_at: '2026-01-01T00:00:00Z', last_test_passed: true, last_test_results: results } } })
    }
    if (path.endsWith('/models/providers/local-1') && method === 'PATCH') {
      server.models = request.postDataJSON().models
      return route.fulfill({ json: server })
    }
    return route.fulfill({ json: {} })
  })
  await page.goto('http://ai-connections.test/')
  for (const asset of output.filter(item => item.type === 'asset' && item.fileName.endsWith('.css'))) await page.addStyleTag({ content: String(asset.source) })
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  await page.evaluate(() => { window.connectionsTest.mounted = true })
  return { page, calls }
}

for (const kind of ['claude', 'antigravity', 'chatgpt']) {
  test(`${kind}: a finished sign-in returns to the list, which shows the connection right away`, async t => {
    const { page } = await boot(t)
    await page.getByTestId(`connection-row-${kind}`).click()
    await page.getByTestId('plan-sign-in').click()
    const row = page.getByTestId(`connection-row-${kind}`)
    await expect(row).toBeVisible()
    await expect(row).toContainText('Connected')
    await expect(row).toContainText('person@example.com · Pro plan')
    await expect(row).toContainText('Manage')
  })
}

test('Claude Code on this computer still needs its own sign-in: the row offers Connect', async t => {
  const { page } = await boot(t, { found: ['claude', 'antigravity'] })
  const claude = page.getByTestId('connection-row-claude')
  await expect(claude).toContainText('Claude Code found on this computer.')
  await expect(claude).toContainText('Connect')
  await expect(claude).not.toContainText('Use')
  await expect(page.getByTestId('connection-row-antigravity')).toContainText('Use')
  await claude.click()
  await expect(page.getByTestId('plan-sign-in')).toBeVisible()
})

test('a new server with one model turns it on and checks it, with a plain status on the row', async t => {
  const { page, calls } = await boot(t, { served: [{ id: 'qwen-small', name: 'qwen-small' }], profileDelayMs: 800 })
  await page.getByTestId('connection-row-local').click()
  await page.getByTestId('local-address').fill('box:1234')
  await page.getByTestId('local-connect').click()
  const status = page.getByTestId('local-model-qwen-small').getByTestId('local-model-status')
  await expect(status).toHaveText('Testing…')
  await expect(page.getByTestId('check-chips')).toHaveCount(0)
  await expect(status).toHaveText('Ready')
  await expect(page.getByTestId('local-model-qwen-small').getByRole('switch')).toBeChecked()
  expect(calls.profile).toEqual(['qwen-small'])
})

test('a new server with several models asks for one, and tests only that one', async t => {
  const { page, calls } = await boot(t, { served: [{ id: 'a', name: 'a' }, { id: 'b', name: 'b' }], profileDelayMs: 800 })
  await page.getByTestId('connection-row-local').click()
  await page.getByTestId('local-address').fill('box:1234')
  await page.getByTestId('local-connect').click()
  await expect(page.getByText('Which model do you want to use?')).toBeVisible()
  expect(calls.profile).toEqual([])
  await page.getByTestId('local-choice-b').click()
  // The server's page, with the pick being tested and the other left off.
  const status = page.getByTestId('local-model-b').getByTestId('local-model-status')
  await expect(status).toHaveText('Testing…')
  await expect(status).toHaveText('Ready')
  await expect(page.getByTestId('local-model-a').getByTestId('local-model-status')).toHaveText('Not tested')
  expect(calls.profile).toEqual(['b'])
})

test('the list says Connected for a server, never a count', async t => {
  const { page } = await boot(t, { served: [{ id: 'qwen-small', name: 'qwen-small' }] })
  await page.getByTestId('connection-row-local').click()
  await page.getByTestId('local-address').fill('box:1234')
  await page.getByTestId('local-connect').click()
  await expect(page.getByTestId('local-model-qwen-small').getByTestId('local-model-status')).toHaveText('Ready')
  await page.getByTestId('connection-back').click()
  const row = page.getByTestId('local-server-row-local-1')
  await expect(row).toContainText('Connected')
  await expect(row).not.toContainText('menu')
})
