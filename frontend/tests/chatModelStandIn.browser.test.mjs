import assert from 'node:assert/strict'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { build } from 'vite'
import { chromium, expect } from '@playwright/test'
import config from '../vite.config.js'

const welcome = ws => ws.send(JSON.stringify({ event: 'connected', data: {} }))

const instrument = { name: 'chat-stand-in-fixture', enforce: 'pre', transform(source, id) {
  if (id.endsWith('/src/views/ChatView.vue')) return source.replace('</script>', 'window.standInView = { chat, messageInput, modelsFetched, sendMessage }; defineExpose({})\n</script>')
} }
const base = config({})
const built = await build({ ...base, configFile: false, logLevel: 'error',
  root: fileURLToPath(new URL('..', import.meta.url)), plugins: [instrument, ...base.plugins],
  define: { ...base.define, 'process.env.NODE_ENV': '"production"' },
  build: { write: false, minify: false, lib: { entry: fileURLToPath(new URL('./fixtures/chatQueue.ts', import.meta.url)), name: 'ChatStandInTest', formats: ['iife'] } },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)

const CLOUD = 'stimma:claude-opus-5-5'
const LOCAL = 'box:qwen'

async function openChat(t, { catalog, inUse, saved = CLOUD }) {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  const writes = []
  const inUseReads = []
  await page.routeWebSocket(/\/ws(\?.*)?$/, welcome)
  await page.route('**/*', async route => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div>' })
    if (request.method() !== 'GET' && path.startsWith('/api/chats/')) writes.push({ method: request.method(), path, body: request.postDataJSON() })
    if (/^\/api\/chats\/\d+$/.test(path)) return route.fulfill({ json: { id: 1, name: 'Old chat', model_slug: saved, generation_settings: {} } })
    // The server answers from the same rule sending a message uses.
    if (path === '/api/chats/1/model-in-use') {
      inUseReads.push(path)
      return route.fulfill({ json: { model_slug: saved, ...inUse } })
    }
    if (path.endsWith('/plan-status')) return route.fulfill({ json: { has_plan: false } })
    if (path.endsWith('/items') && request.method() === 'POST') return route.fulfill({ json: { id: 99, item_type: 'user_message', message_text: request.postDataJSON().message_text } })
    if (path.endsWith('/items')) return route.fulfill({ json: { items: [], has_more: false } })
    if (path === '/api/models/available') return route.fulfill({ json: catalog })
    if (path.includes('skills') || path.includes('markers')) return route.fulfill({ json: [] })
    return route.fulfill({ json: {} })
  })
  await page.goto('http://chat-stand-in.test/')
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  await expect.poll(() => page.evaluate(() => window.standInView?.modelsFetched.value)).toBe(true)
  await expect.poll(() => inUseReads.length).toBeGreaterThan(0)
  return { page, errors, writes }
}

const QWEN = { slug: LOCAL, name: 'Qwen', available: true, selectable: true, source: 'provider', provider_kind: 'local', provider_id: 'box' }

test('a chat whose model is off runs on the inherited one and keeps its own saved', async t => {
  // Stimma Cloud chat models are off for this profile, so the catalog omits them.
  const { page, errors, writes } = await openChat(t, {
    catalog: { models: [QWEN], global_default: LOCAL, role_defaults: {}, cloud_status: 'cloud_chat_off', llm_configured: true },
    inUse: { run_model_slug: LOCAL, stands_in: true },
  })

  await expect(page.getByTestId('chat-model-stand-in')).toHaveText('This chat’s model isn’t available right now. Using Qwen instead.')
  await expect(page.getByText('This chat’s model is no longer available')).toHaveCount(0)
  await expect(page.locator('button[aria-haspopup="dialog"]', { hasText: 'Qwen' })).toBeVisible()

  // Sending works, and nothing ever saved a replacement model on the chat.
  await page.evaluate(() => { window.standInView.messageInput.value = 'hello'; return window.standInView.sendMessage() })
  await expect.poll(() => writes.filter(w => w.path === '/api/chats/1/items').length).toBe(1)
  assert.deepEqual(writes.filter(w => w.method === 'PATCH' && w.body && 'model_slug' in w.body), [])
  assert.equal(await page.evaluate(() => window.standInView.chat.value.model_slug), CLOUD)
  assert.deepEqual(errors, [])
})

test('the stand-in shown is the one the server says runs, not a guess from the model list', async t => {
  // The project's model, not the profile's, is what the server will run.
  const project = { slug: 'box:gemma', name: 'Gemma', available: true, selectable: true, source: 'provider', provider_kind: 'local', provider_id: 'box' }
  const { page, errors } = await openChat(t, {
    catalog: { models: [QWEN, project], global_default: LOCAL, role_defaults: {}, cloud_status: 'not_logged_in', llm_configured: true },
    inUse: { run_model_slug: 'box:gemma', stands_in: true },
  })
  await expect(page.getByTestId('chat-model-stand-in')).toHaveText('This chat’s model isn’t available right now. Using Gemma instead.')
  // The picker names the same model the note does.
  await expect(page.locator('button[aria-haspopup="dialog"]', { hasText: 'Gemma' })).toBeVisible()
  await expect(page.locator('button[aria-haspopup="dialog"]', { hasText: 'Qwen' })).toHaveCount(0)
  assert.deepEqual(errors, [])
})

test('a chat that inherits a model that can’t run sends on the one the server picks instead', async t => {
  // No model of its own; the profile's choice (Stimma Cloud) is off, so the server runs the next one down.
  const { page, errors, writes } = await openChat(t, {
    saved: null,
    catalog: { models: [QWEN], global_default: CLOUD, role_defaults: {}, cloud_status: 'cloud_chat_off', llm_configured: true },
    inUse: { run_model_slug: LOCAL, stands_in: false },
  })
  await expect(page.locator('button[aria-haspopup="dialog"]', { hasText: 'Qwen' })).toBeVisible()
  await expect(page.getByText('This chat’s model is no longer available')).toHaveCount(0)
  await expect(page.getByTestId('chat-model-stand-in')).toHaveCount(0)
  await page.evaluate(() => { window.standInView.messageInput.value = 'hello'; return window.standInView.sendMessage() })
  await expect.poll(() => writes.filter(w => w.path === '/api/chats/1/items').length).toBe(1)
  assert.deepEqual(errors, [])
})

test('a saved model the server can run shows no stand-in', async t => {
  const cloud = { slug: CLOUD, name: 'Opus', available: true, selectable: true, source: 'stimma_cloud', provider_id: 'stimma', legacy: true }
  const { page, errors } = await openChat(t, {
    catalog: { models: [QWEN, cloud], global_default: LOCAL, role_defaults: {}, cloud_status: 'available', llm_configured: true },
    inUse: { run_model_slug: CLOUD, stands_in: false },
  })
  await expect(page.locator('button[aria-haspopup="dialog"]', { hasText: 'Opus' })).toBeVisible()
  await expect(page.getByTestId('chat-model-stand-in')).toHaveCount(0)
  await expect(page.getByText('This chat’s model is no longer available')).toHaveCount(0)
  assert.deepEqual(errors, [])
})
