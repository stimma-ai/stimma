import assert from 'node:assert/strict'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { build } from 'vite'
import { chromium, expect } from '@playwright/test'
import config from '../vite.config.js'

// Setup after "Get started": connect your AI (a plan, a local server, or an
// API key), then generation, then home with the coach mark on Assets.
const base = config({})
const built = await build({ ...base, configFile: false, logLevel: 'error',
  root: fileURLToPath(new URL('..', import.meta.url)),
  define: { ...base.define, 'process.env.NODE_ENV': '"production"' },
  build: { write: false, minify: false, lib: { entry: fileURLToPath(new URL('./fixtures/onboarding.ts', import.meta.url)), name: 'OnboardingTest', formats: ['iife'] } },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)

const CHECKS = ['text', 'tools', 'vision', 'thinking', 'context']
const signedOut = kind => ({ kind, state: 'signed_out', program: null, account: null, plan: null, limit: null, error: null })
const session = (kind, phase, extra = {}) => ({ kind, id: `${kind}-1`, phase, progress: null, message: null, auth_url: 'https://sign-in.example/', input: null, terminal: false, error: null, ...extra })

/**
 * A fresh install's backend. `served` is what the local server lists;
 * `failing` maps a model to the check it fails. Sign-in sessions step
 * through `sessionPhases`, one per poll.
 */
async function boot(t, { manager = false, served = [], failing = {}, profileDelayMs = 300, sessionPhases = [], comfyError = '', headless = false, holdLast = false, terminal = null, plans = {} } = {}) {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } })
  page.setDefaultTimeout(10000)
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  t.after(() => assert.deepEqual(errors, []))

  const state = {
    seen: 0,
    plans: { claude: signedOut('claude'), chatgpt: signedOut('chatgpt'), antigravity: signedOut('antigravity'), ...plans },
    providers: [],
    toolProviders: [],
    folders: [],
    profile: [],
    keys: [],
    inputs: [],
    seenPosts: 0,
    toolCreates: [],
    delayProvider: false,
    folderPatches: [],
    polls: 0,
  }
  // Local servers, added as local-1, local-2, … in order.
  const servers = {}
  const hasAgent = () => state.providers.some(p => p.api_key_set || p.models.some(m => m.enabled && m.last_test_passed))
    || Object.values(state.plans).some(p => p.state === 'connected')

  await page.route('**/*', async route => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    const method = request.method()
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div>' })
    if (path.endsWith('/settings') && method === 'GET') {
      return route.fulfill({ json: {
        readiness: { ready: false, has_agent_llm: hasAgent(), has_generation: state.toolProviders.length > 0, missing: [], wizard_version: 1, wizard_seen_version: state.seen, tour_version: 1, tour_seen_version: 0 },
        folders: state.folders, tool_providers: state.toolProviders,
      } })
    }
    if (path.endsWith('/settings/setup-wizard-seen')) {
      state.seenPosts += 1
      state.seen = 1
      return route.fulfill({ json: { wizard_seen_version: 1 } })
    }
    if (path.endsWith('/settings/folders') && method === 'PATCH') {
      state.folders = request.postDataJSON().folders
      state.folderPatches.push(state.folders.map(f => f.path))
      return route.fulfill({ json: { folders: state.folders } })
    }
    if (path.endsWith('/tools/providers')) return route.fulfill({ json: [
      { provider_id: 'comfyui', provider_name: 'ComfyUI', status: 'connected', management_url: '/manage' },
    ] })
    if (path.endsWith('/tools/providers/tools')) return route.fulfill({ json: [] })
    if (path.endsWith('/tools/test-connection')) {
      return route.fulfill({ json: comfyError ? { success: false, error: comfyError } : { success: true, tool_count: 14 } })
    }
    if (path.endsWith('/settings/tool-providers') && method === 'POST') {
      const body = request.postDataJSON()
      state.toolCreates.push(body)
      if (!state.delayProvider) state.toolProviders.push({ ...body, enabled: true, status: 'connected', tool_count: 14 })
      return route.fulfill({ json: body })
    }
    if (path.endsWith('/ai/connections/')) return route.fulfill({ json: { headless, connections: state.plans } })
    let match = path.match(/\/ai\/connections\/(\w+)\/connect$/)
    if (match) {
      state.polls = 0
      // A program already on this computer goes straight to signing in.
      if (state.plans[match[1]]?.program) return route.fulfill({ json: session(match[1], 'signing_in') })
      return route.fulfill({ json: session(match[1], 'installing', { progress: 40 }) })
    }
    match = path.match(/\/ai\/connections\/sessions\/(\w+)-1\/input$/)
    if (match) {
      state.inputs.push(request.postDataJSON().text)
      state.plans[match[1]] = { ...signedOut(match[1]), state: 'connected', account: 'person@example.com', plan: 'Pro' }
      return route.fulfill({ json: session(match[1], 'done') })
    }
    match = path.match(/\/ai\/connections\/sessions\/(\w+)-1$/)
    if (match) {
      const kind = match[1]
      const step = sessionPhases[state.polls++] || (holdLast && sessionPhases.at(-1)) || 'done'
      // A step is a phase name, or { phase, ...session fields } for a session the test shapes.
      if (typeof step === 'object') return route.fulfill({ json: session(kind, step.phase, step) })
      const next = step
      if (next === 'done') state.plans[kind] = { ...signedOut(kind), state: 'connected', account: 'person@example.com', plan: 'Pro' }
      if (next === 'code') return route.fulfill({ json: session(kind, 'waiting_for_input', { input: { kind: 'code', prompt: 'Paste the code' } }) })
      return route.fulfill({ json: session(kind, next) })
    }
    if (path.endsWith('/models/providers') && method === 'POST') {
      const body = request.postDataJSON()
      if (body.kind === 'local') {
        const id = `local-${Object.keys(servers).length + 1}`
        const host = String(body.base_url).replace(/^https?:\/\//, '').replace(/\/v1$/, '')
        servers[id] = { id, kind: 'local', name: host, base_url: `http://${host}/v1`, enabled: true, models: [] }
        state.providers.push(servers[id])
        return route.fulfill({ json: servers[id] })
      }
      state.keys.push(body)
      // The backend switches on starter models when a key is saved.
      const keyed = { id: `${body.kind}-1`, kind: body.kind, name: body.kind, base_url: '', enabled: true, api_key_set: true, last_test_passed: null, models: [] }
      state.providers.push(keyed)
      return route.fulfill({ json: keyed })
    }
    if (path.endsWith('/models/providers')) return route.fulfill({ json: { providers: state.providers } })
    match = path.match(/\/models\/providers\/(local-\d+)(\/.*)?$/)
    const local = match && servers[match[1]]
    if (local && match[2] === '/models') return route.fulfill({ json: { models: served } })
    if (local && match[2] === '/models/profile') {
      const body = request.postDataJSON()
      state.profile.push(body.model_id)
      await new Promise(resolve => setTimeout(resolve, profileDelayMs))
      const failed = failing[body.model_id]
      const results = Object.fromEntries(CHECKS.map(key => [key, { passed: key !== failed }]))
      return route.fulfill({ json: { model: { id: `${local.id}:${body.model_id}`, model_id: body.model_id, name: body.name, enabled: false, max_context_tokens: 32768, reasoning: { mode: 'optional' }, last_tested_at: '2026-01-01T00:00:00Z', last_test_passed: !failed, last_test_results: results } } })
    }
    if (local && !match[2] && method === 'PATCH') {
      local.models = request.postDataJSON().models
      return route.fulfill({ json: local })
    }
    if (local && !match[2] && method === 'DELETE') {
      state.providers = state.providers.filter(p => p.id !== local.id)
      delete servers[local.id]
      return route.fulfill({ json: {} })
    }
    return route.fulfill({ json: {} })
  })
  // A sign-in terminal's socket, served by the test (routed before the page loads).
  if (terminal) await page.routeWebSocket(/\/ai\/connections\/sessions\/[\w-]+\/terminal$/, terminal)
  await page.goto(manager ? 'http://onboarding.test/?manager' : 'http://onboarding.test/')
  for (const asset of output.filter(item => item.type === 'asset' && item.fileName.endsWith('.css'))) await page.addStyleTag({ content: String(asset.source) })
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  await page.evaluate(() => window.onboardingTest.start())
  await expect(page.getByRole('heading', { name: 'Connect your AI' })).toBeVisible()
  return { page, state }
}

test('a server with one model is tested at once and reads Ready; step 2 calls it "Your AI"', async t => {
  const { page, state } = await boot(t, { served: [{ id: 'qwen-small', name: 'qwen-small' }], profileDelayMs: 800 })
  await page.getByTestId('setup-local').click()
  await page.getByRole('button', { name: /^LM Studio/ }).click()
  await expect(page.getByTestId('setup-local-address')).toHaveValue('localhost:1234')
  await page.getByTestId('setup-local-address').fill('box:1234')
  await page.getByTestId('setup-local-add').click()
  const row = page.getByTestId('setup-server-local-1')
  await expect(row).toHaveAttribute('data-state', 'testing')
  await expect(row).toContainText('Testing…')
  await expect(row).toContainText('Testing model capabilities. This may take a moment.')
  await expect(row).toHaveAttribute('data-state', 'ready')
  await expect(row).toContainText('Ready')
  assert.deepEqual(state.profile, ['qwen-small'])
  assert.equal(server(state).models[0].enabled, true)

  await page.getByTestId('setup-continue').click()
  await expect(page.getByTestId('setup-ready-title')).toHaveText('Your AI is ready')
  await expect(page.getByText('Tell it what you want to make.')).toBeVisible()
  await expect(page.getByText('Want image and video generation too?')).toBeVisible()
  // With AI, Start creating is in the footer, below the generation choices.
  await expect(page.getByTestId('setup-continue')).toHaveCount(0)
  const cards = await page.getByTestId('setup-comfy').boundingBox()
  const start = await page.getByTestId('setup-start').boundingBox()
  assert.ok(start.y > cards.y + cards.height)
  await expect(page.getByText(/chat and the agent/i)).toHaveCount(0)
})

function server(state) {
  return state.providers.find(p => p.id === 'local-1')
}

test('a second server added while the first is testing is tested too', async t => {
  const { page, state } = await boot(t, { served: [{ id: 'qwen-small', name: 'qwen-small' }], profileDelayMs: 1500 })
  await page.getByTestId('setup-local').click()
  await page.getByTestId('setup-local-address').fill('box:1234')
  await page.getByTestId('setup-local-add').click()
  await expect(page.getByTestId('setup-server-local-1')).toHaveAttribute('data-state', 'testing')
  await page.getByTestId('setup-local').click()
  await page.getByTestId('setup-local-address').fill('other:1234')
  await page.getByTestId('setup-local-add').click()
  await expect(page.getByTestId('setup-server-local-2')).toHaveAttribute('data-state', 'testing')
  await expect(page.getByTestId('setup-server-local-1')).toHaveAttribute('data-state', 'ready')
  await expect(page.getByTestId('setup-server-local-2')).toHaveAttribute('data-state', 'ready')
  assert.deepEqual(state.profile, ['qwen-small', 'qwen-small'])
})

test('several models: pick one; only the pick is tested; a failure says what is missing', async t => {
  const served = [{ id: 'tiny', name: 'tiny' }, { id: 'big', name: 'big' }]
  const { page, state } = await boot(t, { served, failing: { tiny: 'tools' } })
  await page.getByTestId('setup-local').click()
  await page.getByTestId('setup-local-address').fill('box:1234')
  await page.getByTestId('setup-local-add').click()
  await expect(page.getByText('Which model do you want to use?')).toBeVisible()
  // A plain list: no switches.
  await expect(page.getByRole('switch')).toHaveCount(0)
  await page.getByTestId('local-choice-tiny').click()

  const row = page.getByTestId('setup-server-local-1')
  await expect(row).toContainText('Not compatible')
  await expect(row.getByTestId('setup-server-failure')).toHaveText('Stimma requires models that support tool calling and images. This model does not appear to support tool calling.')
  await expect(row.getByRole('button', { name: 'Test again' })).toHaveCount(0)
  await expect(row.getByText('See results')).toHaveCount(0)
  assert.deepEqual(state.profile, ['tiny'])

  // Pick another: the failed one can't be picked again.
  await row.getByRole('button', { name: 'Pick another model' }).click()
  await expect(page.getByTestId('local-choice-tiny')).toBeDisabled()
  await expect(page.getByTestId('local-choice-tiny')).toContainText('Not compatible')
  await page.getByTestId('local-choice-big').click()
  await expect(row).toContainText('Ready')
  assert.deepEqual(state.profile, ['tiny', 'big'])
})

test('one model that fails offers Test again and Remove', async t => {
  const { page, state } = await boot(t, { served: [{ id: 'tiny', name: 'tiny' }], failing: { tiny: 'vision' } })
  await page.getByTestId('setup-local').click()
  await page.getByTestId('setup-local-address').fill('box:1234')
  await page.getByTestId('setup-local-add').click()
  const row = page.getByTestId('setup-server-local-1')
  await expect(row.getByTestId('setup-server-failure')).toHaveText('Stimma requires models that support tool calling and images. This model does not appear to support images.')
  await row.getByRole('button', { name: 'Test again' }).click()
  await expect.poll(() => state.profile.length).toBe(2)
  await expect(row).toContainText('Not compatible')
  await row.getByRole('button', { name: 'Remove' }).click()
  await expect(row).toHaveCount(0)
  assert.equal(server(state), undefined)
})

test('an API key ends on "<service> connected", with no model list', async t => {
  const { page, state } = await boot(t)
  await page.getByTestId('setup-key').click()
  const services = page.locator('[data-testid^="setup-key-kind-"]')
  await expect(services).toHaveCount(5)
  const names = ['OpenRouter', 'OpenAI', 'Anthropic', 'Gemini', 'Together AI']
  for (const [index, name] of names.entries()) await expect(services.nth(index)).toContainText(name)
  await page.getByTestId('setup-key-kind-together').click()
  await expect(page.getByTestId('setup-key-input')).toHaveAttribute('placeholder', 'Paste your Together AI key')
  await page.getByTestId('setup-key-input').fill('tg-secret')
  await page.getByTestId('setup-key-connect').click()
  await expect(page.getByTestId('setup-key-done')).toContainText('Together AI connected')
  await expect(page.getByRole('switch')).toHaveCount(0)
  assert.deepEqual(state.keys.map(k => [k.kind, k.api_key]), [['together', 'tg-secret']])
  const row = page.getByTestId('setup-key-together')
  await expect(row).toContainText('Together AI')
  await expect(row).toContainText('••••••••••••')
  await expect(row).toContainText('Connected')
  await page.getByRole('button', { name: 'Done' }).click()
  await page.getByTestId('setup-continue').click()
  // Together AI serves many AIs, so step 2 names none of them.
  await expect(page.getByTestId('setup-ready-title')).toHaveText('Your AI is ready')
  await expect(page.getByText('Tell it what you want to make.')).toBeVisible()
})

test('an Anthropic key names the AI it runs, not the service', async t => {
  const { page } = await boot(t)
  await page.getByTestId('setup-key').click()
  await page.getByTestId('setup-key-kind-anthropic').click()
  await page.getByTestId('setup-key-input').fill('sk-ant-secret')
  await page.getByTestId('setup-key-connect').click()
  await expect(page.getByTestId('setup-key-done')).toContainText('Anthropic connected')
  await page.getByRole('button', { name: 'Done' }).click()
  await page.getByTestId('setup-continue').click()
  await expect(page.getByTestId('setup-ready-title')).toHaveText('Claude is ready')
  await expect(page.getByText('Tell Claude what you want to make.')).toBeVisible()
})

test('Claude: the tile installs, signs in and closes into a connected tile; clicking it shows Sign out', async t => {
  const { page } = await boot(t, { sessionPhases: ['installing', 'signing_in', 'done'] })
  const tile = page.getByTestId('plan-tile-claude')
  await expect(tile).toContainText('Pro or Max plan')
  await tile.click()
  const steps = page.getByTestId('plan-setup-claude')
  await expect(steps.getByTestId('plan-step-0')).toHaveAttribute('data-state', 'now')
  await expect(steps).toContainText('Install Claude Code')
  await expect(steps).toContainText('Sign in to Claude in your browser')
  await expect(steps).toHaveCount(0)
  await expect(tile).toContainText('person@example.com')
  await expect(tile).toContainText('Connected · Pro')
  await tile.click()
  await expect(page.getByTestId('plan-setup-claude')).toContainText('Signed in as person@example.com · Pro plan')
  await expect(page.getByTestId('plan-setup-claude').getByRole('button', { name: 'Sign out' })).toBeVisible()
  await expect(page.getByText('Manage')).toHaveCount(0)
  await page.getByTestId('setup-continue').click()
  await expect(page.getByTestId('setup-ready-title')).toHaveText('Claude is ready')
  await expect(page.getByText('Tell Claude what you want to make.')).toBeVisible()
})

test('Claude Code already on this computer: the tile goes straight to signing in to Claude', async t => {
  const found = { ...signedOut('claude'), program: { name: 'Claude Code', source: 'own', version: '2.1.0', update_available: false } }
  const { page } = await boot(t, { plans: { claude: found }, sessionPhases: ['signing_in', 'signing_in', 'done'] })
  const tile = page.getByTestId('plan-tile-claude')
  await expect(tile).toContainText('On this computer')
  await tile.click()
  const steps = page.getByTestId('plan-setup-claude')
  await expect(steps.getByTestId('plan-step-0')).toHaveAttribute('data-state', 'done')
  await expect(steps.getByTestId('plan-step-1')).toHaveAttribute('data-state', 'now')
  await expect(steps.getByTestId('plan-step-1')).toContainText('Sign in to Claude in your browser')
  await expect(tile).toContainText('Connected · Pro')
})

test('Claude: a code the sign-in page shows is pasted in place', async t => {
  const { page, state } = await boot(t, { holdLast: true, sessionPhases: [
    { phase: 'waiting_for_input', auth_url: 'https://claude.com/cai/oauth/authorize?code=true&state=s', input: { kind: 'code', prompt: 'If the page shows a code, paste it here.' } },
  ] })
  await page.getByTestId('plan-tile-claude').click()
  const steps = page.getByTestId('plan-setup-claude')
  await expect(steps.getByTestId('plan-step-1')).toHaveAttribute('data-state', 'now')
  await expect(steps).toContainText('If the page shows a code, paste it here.')
  await steps.getByTestId('sign-in-paste').fill('abc#s')
  await steps.getByRole('button', { name: 'Connect' }).click()
  await expect(page.getByTestId('plan-tile-claude')).toContainText('Connected · Pro')
  assert.deepEqual(state.inputs, ['abc#s'])
})

test('Antigravity: the code Google shows is pasted in place', async t => {
  const { page, state } = await boot(t, { sessionPhases: ['code'] })
  await page.getByTestId('plan-tile-antigravity').click()
  const steps = page.getByTestId('plan-setup-antigravity')
  await expect(steps.getByTestId('plan-step-2')).toHaveAttribute('data-state', 'now')
  await expect(steps).toContainText('Paste the code Google shows you')
  await steps.getByTestId('sign-in-paste').fill('4/0abc')
  await steps.getByRole('button', { name: 'Connect' }).click()
  await expect(page.getByTestId('plan-tile-antigravity')).toContainText('Connected · Pro')
  assert.deepEqual(state.inputs, ['4/0abc'])
})

// Headless: the server runs elsewhere (Docker on another machine), so nothing
// can return to its own address. Each plan signs in from any device instead.

test('headless ChatGPT: open the link on any device, then paste the address it lands on', async t => {
  const authUrl = 'https://auth.openai.com/api/accounts/authorize?client_id=stimma&state=s'
  const { page, state } = await boot(t, { headless: true, holdLast: true, sessionPhases: [
    { phase: 'waiting_for_input', auth_url: authUrl, input: { kind: 'url', prompt: 'Paste the address of the page you land on.' } },
  ] })
  await page.getByTestId('plan-tile-chatgpt').click()
  const steps = page.getByTestId('plan-setup-chatgpt')
  await expect(steps).toContainText('Sign in on any device, then paste the address you land on')
  await expect(steps.locator('code')).toHaveText(authUrl)
  await expect(steps.getByRole('button', { name: 'Copy link' })).toBeVisible()
  await expect(steps).toContainText("The page won't load. Copy its address anyway.")
  await steps.getByTestId('sign-in-paste').fill('http://127.0.0.1:1455/auth/callback?code=abc&state=s')
  await steps.getByRole('button', { name: 'Connect' }).click()
  await expect(page.getByTestId('plan-tile-chatgpt')).toContainText('Connected · Pro')
  assert.deepEqual(state.inputs, ['http://127.0.0.1:1455/auth/callback?code=abc&state=s'])
})

test('ChatGPT: a plan OpenAI refuses says so and offers another account', async t => {
  const { page } = await boot(t, { holdLast: true, sessionPhases: [
    { phase: 'error', terminal: true, error: { code: 'plan_not_supported', message: "OpenAI doesn't allow this ChatGPT plan to be used in other apps." } },
  ] })
  await page.getByTestId('plan-tile-chatgpt').click()
  const refused = page.getByTestId('chatgpt-plan-refused')
  await expect(refused).toContainText("OpenAI doesn't allow this ChatGPT plan to be used in other apps.")
  await expect(refused.getByRole('button', { name: 'Try another account' })).toBeVisible()
})

test('ChatGPT: a missing permission is not mistaken for a refused plan', async t => {
  const { page } = await boot(t, { holdLast: true, sessionPhases: [
    { phase: 'error', terminal: true, error: { code: 'plan_not_enabled', message: 'Stimma needs permission to use your ChatGPT plan. Sign in again and allow it.' } },
  ] })
  await page.getByTestId('plan-tile-chatgpt').click()
  await expect(page.getByTestId('plan-setup-chatgpt')).toContainText('Stimma needs permission to use your ChatGPT plan.')
  await expect(page.getByTestId('chatgpt-plan-refused')).toHaveCount(0)
})

test('headless Antigravity: sign in with Google on any device and paste its code here', async t => {
  const { page, state } = await boot(t, { headless: true, holdLast: true, sessionPhases: [
    { phase: 'waiting_for_input', auth_url: 'https://accounts.google.com/o/oauth2/auth?client_id=agy', input: { kind: 'code', prompt: 'Paste the code from the Google sign-in page.' } },
  ] })
  await page.getByTestId('plan-tile-antigravity').click()
  const steps = page.getByTestId('plan-setup-antigravity')
  await expect(steps.getByTestId('plan-step-1')).toContainText('Sign in with Google on any device')
  await expect(steps.getByTestId('plan-step-2')).toHaveAttribute('data-state', 'now')
  await expect(steps.locator('code')).toHaveText('https://accounts.google.com/o/oauth2/auth?client_id=agy')
  await expect(steps.getByRole('button', { name: 'Copy link' })).toBeVisible()
  await steps.getByTestId('sign-in-paste').fill('4/0AVG7fiQ-code')
  await steps.getByRole('button', { name: 'Connect' }).click()
  await expect(page.getByTestId('plan-tile-antigravity')).toContainText('Connected · Pro')
  assert.deepEqual(state.inputs, ['4/0AVG7fiQ-code'])
})

test("headless Claude: sign-in runs in a small terminal, and the code goes to Claude Code's own prompt", async t => {
  const phases = [{ phase: 'signing_in', terminal: true, message: 'Finish signing in to Claude below.', auth_url: 'https://claude.com/cai/oauth/authorize?code=true&state=s' }]
  const typed = []
  const { page, state } = await boot(t, { headless: true, holdLast: true, sessionPhases: phases, terminal: ws => {
    // Stands in for Claude Code's sign-in prompt on the server's terminal.
    ws.send(Buffer.from('Paste code here if prompted > '))
    ws.onMessage(message => {
      typed.push(typeof message === 'string' ? message : Buffer.from(message).toString())
      if (typed.join('').includes('\r')) {
        ws.send(Buffer.from('\r\nLogin successful.\r\n'))
        phases.push('done')
      }
    })
  } })
  await page.getByTestId('plan-tile-claude').click()
  const steps = page.getByTestId('plan-setup-claude')
  await expect(steps.getByTestId('plan-step-1')).toContainText('Sign in to Claude')
  const terminal = steps.getByTestId('sign-in-terminal')
  await expect(terminal).toContainText('Claude Code')
  await expect(terminal).toContainText('Paste code here if prompted')
  await expect(terminal.getByRole('button', { name: 'Copy link' })).toBeVisible()
  await terminal.locator('.xterm').click()
  await page.keyboard.type('pasted-code')
  await page.keyboard.press('Enter')
  await expect(page.getByTestId('plan-tile-claude')).toContainText('Connected · Pro')
  const keys = typed.filter(m => !m.startsWith('{')).join('')
  assert.equal(keys, 'pasted-code\r')
  assert.ok(typed.some(m => m.startsWith('{"resize":')), 'the terminal tells the program its size')
  assert.deepEqual(state.inputs, [], 'the code goes to Claude Code, never through Stimma')
})

test('no AI: generation step, then "Continue without AI?" with its two buttons', async t => {
  const { page, state } = await boot(t)
  await page.getByTestId('setup-skip').click()
  await expect(page.getByRole('heading', { name: 'Add image and video generation' })).toBeVisible()
  await expect(page.getByText('Make new images and video from a prompt.')).toBeVisible()
  await expect(page.getByTestId('setup-back')).toBeVisible()
  await page.getByTestId('setup-continue').click()

  const screen = page.getByTestId('setup-no-ai')
  await expect(screen.getByRole('heading', { name: 'Continue without AI?' })).toBeVisible()
  await expect(screen).toContainText('You can connect it anytime in Settings.')
  await expect(page.getByTestId('setup-without-ai')).toHaveText('Continue without AI')
  await expect(page.getByTestId('setup-connect-ai')).toHaveText('Connect your AI')
  await page.getByTestId('setup-connect-ai').click()
  await expect(page.getByRole('heading', { name: 'Connect your AI' })).toBeVisible()

  await page.getByTestId('setup-skip').click()
  await page.getByTestId('setup-continue').click()
  await page.getByTestId('setup-without-ai').click()
  await expect(page.getByTestId('readiness-panel')).toHaveCount(0)
  await expect.poll(() => state.seenPosts).toBe(1)
})

test('ComfyUI: one button checks the address and adds it', async t => {
  const { page, state } = await boot(t)
  await page.getByTestId('setup-skip').click()
  await page.getByTestId('setup-comfy-address').fill('renderbox:8188')
  await page.getByTestId('setup-comfy-add').click()
  const row = page.getByTestId('setup-comfy')
  await expect(row).toContainText('Connected')
  await expect(row).toContainText('renderbox:8188 · 14 workflows ready')
  assert.deepEqual(state.toolCreates, [{ id: 'comfyui', name: 'ComfyUI', type: 'websocket', url: 'ws://renderbox:8188/stp-v1' }])
})

test('ComfyUI: a stale settings read after save keeps the confirmation and prevents another add', async t => {
  const { page, state } = await boot(t)
  state.delayProvider = true
  await page.getByTestId('setup-skip').click()
  await page.getByTestId('setup-comfy-address').fill('renderbox:8188')
  await page.getByTestId('setup-comfy-add').dblclick()
  const row = page.getByTestId('setup-comfy')
  await expect(row.getByRole('status')).toHaveText('Added')
  await expect(row).toContainText('renderbox:8188')
  await expect(page.getByTestId('setup-comfy-add')).toHaveCount(0)
  await page.getByTestId('setup-back').click()
  await expect(page.getByTestId('generation-step')).toHaveCount(0)
  await page.getByTestId('setup-skip').click()
  await expect(row.getByRole('status')).toHaveText('Added')
  await expect(page.getByTestId('setup-comfy-add')).toHaveCount(0)
  assert.equal(state.toolCreates.length, 1)
})

test('ComfyUI: says to install the Stimma extension, and says so again when ComfyUI answers without it', async t => {
  const { page, state } = await boot(t, { comfyError: 'server rejected WebSocket connection: HTTP 404' })
  await page.getByTestId('setup-skip').click()
  await expect(page.getByTestId('setup-comfy-extension')).toContainText('Install the Stimma extension in ComfyUI first.')
  await expect(page.getByTestId('setup-comfy-extension').getByRole('link', { name: /Setup guide/ })).toBeVisible()
  await page.getByTestId('setup-comfy-address').fill('renderbox:8188')
  await page.getByTestId('setup-comfy-add').click()
  await expect(page.getByTestId('setup-comfy-failure')).toHaveText('Stimma extension not found. Install the Stimma extension in ComfyUI, restart ComfyUI, and try again.')
  assert.deepEqual(state.toolCreates, [])
})

test('ComfyUI: one already added (by an earlier try) reads Connected instead of failing to add again', async t => {
  const { page, state } = await boot(t)
  await page.getByTestId('setup-skip').click()
  await expect(page.getByTestId('setup-comfy-address')).toBeVisible()
  state.toolProviders.push({ id: 'comfyui', name: 'ComfyUI', type: 'websocket', url: 'ws://renderbox:8188/stp-v1', enabled: true, status: 'connected', tool_count: 14 })
  await page.getByTestId('setup-comfy-address').fill('renderbox:8188')
  await page.getByTestId('setup-comfy-add').click()
  await expect(page.getByTestId('setup-comfy')).toContainText('Connected')
  await expect(page.getByTestId('setup-comfy-failure')).toHaveCount(0)
  assert.deepEqual(state.toolCreates, [])
})

test('finishing marks setup done; the Assets coach mark adds folders through the picker, once', async t => {
  const { page, state } = await boot(t, { sessionPhases: ['done'] })
  await page.getByTestId('plan-tile-chatgpt').click()
  await expect(page.getByTestId('plan-tile-chatgpt')).toContainText('Connected · Pro')
  await page.getByTestId('setup-continue').click()
  await page.getByTestId('setup-start').click()
  await expect(page.getByTestId('readiness-panel')).toHaveCount(0)
  await expect.poll(() => state.seenPosts).toBe(1)
  const flags = await page.evaluate(() => {
    const key = Object.keys(localStorage).find(k => k.endsWith('_global_onboarding_completed'))
    return key ? localStorage.getItem(key) : null
  })
  assert.equal(flags, '1')

  const mark = page.getByTestId('folders-coachmark')
  await expect(mark).toContainText('Bring in your images')
  await expect(mark).toContainText('Add the folders where you keep your images and past generations. Your files stay where they are.')
  await mark.getByRole('button', { name: 'Add folders' }).click()
  await expect.poll(() => page.evaluate(() => window.onboardingTest.pickerOpen())).toBe(true)
  await page.evaluate(() => window.onboardingTest.pick('/data/pictures'))
  await expect(mark).toContainText('Adding your images')
  await expect(mark).toContainText('/data/pictures')
  await expect(mark).toContainText('They\'ll show up in Assets as Stimma finds them. You can keep working.')

  await mark.getByRole('button', { name: 'Add another folder' }).click()
  await page.evaluate(() => window.onboardingTest.pick('/data/renders'))
  await expect(mark).toContainText('/data/renders')
  assert.deepEqual(state.folderPatches, [['/data/pictures'], ['/data/pictures', '/data/renders']])

  await mark.getByRole('button', { name: 'Done' }).click()
  await expect(mark).toHaveCount(0)
  const seen = await page.evaluate(() => {
    const key = Object.keys(localStorage).find(k => k.endsWith('_global_folders_coachmark'))
    return key ? localStorage.getItem(key) : null
  })
  assert.equal(seen, 'seen')
})

test('finishing setup leaves the manager hint on Home for its first interaction', async t => {
  const { page } = await boot(t, { manager: true })
  const hint = page.locator('[data-provider-hint]')
  await expect(hint).toBeAttached()
  await page.getByTestId('setup-skip').click()
  await page.getByTestId('setup-continue').click()
  await page.getByTestId('setup-without-ai').click()
  await expect(page.getByTestId('readiness-panel')).toHaveCount(0)
  await expect(hint).toBeVisible()
})
