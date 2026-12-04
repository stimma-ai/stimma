import assert from 'node:assert/strict'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { build } from 'vite'
import { chromium, expect } from '@playwright/test'
import config from '../vite.config.js'

// A ChatGPT plan limit in a chat: Manage usage is the card's main action and
// opens the plan's own usage page (OpenAI's sign-in rules).

const welcome = ws => ws.send(JSON.stringify({ event: 'connected', data: {} }))
const base = config({})
const built = await build({ ...base, configFile: false, logLevel: 'error',
  root: fileURLToPath(new URL('..', import.meta.url)),
  define: { ...base.define, 'process.env.NODE_ENV': '"production"' },
  build: { write: false, minify: false, lib: { entry: fileURLToPath(new URL('./fixtures/chatQueue.ts', import.meta.url)), name: 'ChatGPTLimitTest', formats: ['iife'] } },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)

const PLAN = 'chatgpt-1:gpt-6-luna'
const USAGE_PAGE = 'https://chatgpt.com/settings/usage'
const MODEL = { slug: PLAN, name: 'GPT-6 Luna', available: true, selectable: true, source: 'provider', provider_kind: 'chatgpt', provider_id: 'chatgpt-1', provider_name: 'ChatGPT' }
const connected = { chatgpt: { kind: 'chatgpt', state: 'connected', program: null, account: 'someone@example.com', plan: 'Plus', limit: null, error: null, manage_usage_url: USAGE_PAGE } }

function errorItem(id, errorType, summary, extra = {}) {
  return { id, chat_id: 1, item_type: 'error', message_text: summary, created_at: '2026-12-04T12:00:00Z',
    item_metadata: { error_type: errorType, error_summary: summary, raw_error: '', ...extra } }
}

async function openChat(t, items) {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  await page.routeWebSocket(/\/ws(\?.*)?$/, welcome)
  await page.route('**/*', async route => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div>' })
    if (/^\/api\/chats\/\d+$/.test(path)) return route.fulfill({ json: { id: 1, name: 'Plan chat', model_slug: PLAN, generation_settings: {} } })
    if (path === '/api/chats/1/model-in-use') return route.fulfill({ json: { model_slug: PLAN, run_model_slug: PLAN } })
    if (path.endsWith('/plan-status')) return route.fulfill({ json: { has_plan: false } })
    if (path.endsWith('/items')) return route.fulfill({ json: { items, has_more: false } })
    if (path === '/api/models/available') return route.fulfill({ json: { models: [MODEL], global_default: PLAN, role_defaults: {}, cloud_status: 'cloud_chat_off', llm_configured: true } })
    if (path === '/api/ai/connections/') return route.fulfill({ json: { headless: false, connections: connected } })
    if (path.includes('skills') || path.includes('markers')) return route.fulfill({ json: [] })
    return route.fulfill({ json: {} })
  })
  await page.goto('http://chatgpt-limit.test/')
  await page.evaluate(() => { window.opened = []; window.open = url => { window.opened.push(url); return null } })
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  return { page, errors }
}

test('a ChatGPT plan limit leads with Manage usage, which opens the plan’s usage page', async t => {
  const { page, errors } = await openChat(t, [
    errorItem(5, 'chatgpt_rate_limited', 'ChatGPT plan limit reached.', { resets_at: '2026-12-04T17:30:00Z' }),
  ])
  const actions = page.getByTestId('chatgpt-limit-actions')
  await expect(actions.getByRole('button')).toHaveText(['Manage usage', 'Try again'])
  await expect(page.getByText(/ChatGPT plan limit reached\. Resets at /)).toBeVisible()
  await actions.getByRole('button', { name: 'Manage usage' }).click()
  await expect.poll(() => page.evaluate(() => window.opened)).toEqual([USAGE_PAGE])
  assert.deepEqual(errors, [])
})

test('other errors keep their own actions', async t => {
  const { page } = await openChat(t, [errorItem(5, 'provider_rate_limited', 'The provider rate limit was reached.')])
  await expect(page.getByText('The provider rate limit was reached.').first()).toBeVisible()
  await expect(page.getByRole('button', { name: 'Try again' })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Manage usage' })).toHaveCount(0)
})
