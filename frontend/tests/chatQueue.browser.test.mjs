import assert from 'node:assert/strict'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { build } from 'vite'
import { chromium, expect } from '@playwright/test'
import config from '../vite.config.js'

const instrument = {
  name: 'chat-queue-fixture',
  enforce: 'pre',
  transform(source, id) {
    if (id.endsWith('/src/views/ChatView.vue')) {
      return source.replace(
        '</script>',
        'const __viewHandle = { docked: Boolean(props.docked), agentRunning, messageInput, messageQueue, modelsFetched, loadQueue, replayAttachments }; window.chatQueueViews = window.chatQueueViews || []; window.chatQueueViews.push(__viewHandle); if (!props.docked) window.chatQueueView = __viewHandle; else window.chatDockView = __viewHandle; defineExpose({})\n</script>',
      )
    }
  },
}

const base = config({})
const built = await build({
  ...base,
  configFile: false,
  logLevel: 'error',
  root: fileURLToPath(new URL('..', import.meta.url)),
  plugins: [instrument, ...base.plugins],
  define: { ...base.define, 'process.env.NODE_ENV': '"production"' },
  build: {
    write: false,
    minify: false,
    lib: {
      entry: fileURLToPath(new URL('./fixtures/chatQueue.ts', import.meta.url)),
      name: 'ChatQueueTest',
      formats: ['iife'],
    },
  },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)
const bundle = output.find(item => item.type === 'chunk').code

// A WebSocket the test drives: the page connects to it, the test emits events.
function installFakeWebSocket() {
  const sockets = []
  class FakeWebSocket {
    static CONNECTING = 0
    static OPEN = 1
    static CLOSING = 2
    static CLOSED = 3
    constructor(url) {
      this.url = url
      this.readyState = FakeWebSocket.OPEN
      sockets.push(this)
      setTimeout(() => {
        if (typeof this.onopen === 'function') this.onopen({})
      }, 0)
    }
    send() {}
    close() { this.readyState = FakeWebSocket.CLOSED }
  }
  window.WebSocket = FakeWebSocket
  window.__emitWsEvent = (event, data) => {
    const payload = JSON.stringify({ event, data })
    for (const s of sockets) {
      if (s.readyState === FakeWebSocket.OPEN && typeof s.onmessage === 'function') {
        s.onmessage({ data: payload })
      }
    }
  }
}

const MODELS = {
  models: [{ slug: 'test', name: 'Test', available: true, selectable: true, source: 'endpoint' }],
  global_default: 'test',
  cloud_status: 'available',
  llm_configured: true,
}

async function backgroundChat(t) {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  await page.addInitScript(installFakeWebSocket)
  const task = { id: 'bg-1', label: 'Analyzing rhythm', state: 'running', counts: {}, items: [] }
  const server = {
    tasks: [task], loads: 0, stops: [], hold: null,
    cancel: route => route.fulfill({ json: { ...task, state: 'completed' } }),
  }
  await page.route('**/*', async route => {
    const req = route.request()
    const path = new URL(req.url()).pathname
    const id = Number(path.split('/')[3])
    const reply = json => route.fulfill({ json })
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div>' })
    if (/^\/api\/chats\/\d+$/.test(path)) return reply({ id, name: 'Music', model_slug: 'test', generation_settings: {} })
    if (path.endsWith('/background')) {
      server.loads++
      const tasks = server.tasks
      if (server.hold) await server.hold
      return reply({ tasks })
    }
    if (path.endsWith('/background/bg-1/cancel') && req.method() === 'POST') {
      server.stops.push(id)
      return server.cancel(route)
    }
    if (path.endsWith('/background/bg-1/items')) return reply({ items: [], total_items: 0, elapsed_s: 420 })
    if (path.endsWith('/items')) return reply({ items: [], has_more: false })
    if (path === '/api/models/available') return reply(MODELS)
    if (path.includes('skills') || path.includes('markers')) return reply([])
    return reply({})
  })
  await page.goto('http://chat-queue.test/')
  await page.addScriptTag({ content: bundle })
  const strip = page.locator('[data-chat-activity]')
  const stop = strip.getByRole('button', { name: 'Stop', exact: true })
  await expect(strip).toContainText(task.label)
  await page.evaluate(() => window.queueTest.useWebSocket().connect())
  await expect.poll(() => server.loads).toBeGreaterThanOrEqual(2)
  return { page, server, task, strip, stop, errors }
}

test('a failed stop can be retried, and a missing background task disappears without a socket event', async t => {
  const { server, strip, stop, errors } = await backgroundChat(t)
  let release
  server.cancel = async route => {
    await new Promise(resolve => { release = resolve })
    await route.fulfill({ status: 503, json: { detail: 'Unavailable' } })
  }
  await stop.click()
  await expect(strip.getByRole('button', { name: 'Stopping' })).toBeDisabled()
  await expect.poll(() => typeof release).toBe('function')
  release()
  await expect(stop).toBeEnabled()
  server.cancel = route => route.fulfill({ status: 404, json: { detail: 'Gone' } })
  await stop.click()
  await expect(strip).toHaveCount(0)
  assert.deepEqual(server.stops, [1, 1])
  assert.deepEqual(errors, [])
})

test('code-only tasks show elapsed time, and an unconfirmed stop never hides the work', async t => {
  const { server, strip, stop, task, errors } = await backgroundChat(t)
  await strip.getByRole('button', { name: task.label }).click()
  await expect(strip).toContainText('Running code · 7m elapsed')
  server.cancel = route => route.fulfill({ json: {} })
  await stop.click()
  await expect(stop).toBeEnabled()
  await expect(strip).toContainText(task.label)
  assert.deepEqual(server.stops, [1])
  assert.deepEqual(errors, [])
})

test('a stalled stop request times out and releases the button for a retry', async t => {
  const { page, server, strip, stop, errors } = await backgroundChat(t)
  await page.clock.install()
  let release
  const complete = server.cancel
  server.cancel = async route => {
    await new Promise(resolve => { release = resolve })
    await route.abort().catch(() => {})
  }
  await stop.click()
  await expect.poll(() => typeof release).toBe('function')
  await expect(strip.getByRole('button', { name: 'Stopping' })).toBeDisabled()
  await page.clock.fastForward(10_001)
  await expect(stop).toBeEnabled()
  release()
  server.cancel = complete
  await stop.click()
  await expect(strip).toHaveCount(0)
  assert.deepEqual(server.stops, [1, 1])
  assert.deepEqual(errors, [])
})

test('accepted stops stay visible while native work drains, then clear even if the finish event is lost', async t => {
  const { server, task, strip, stop, errors } = await backgroundChat(t)
  server.cancel = route => route.fulfill({ json: { ...task, stopping: true } })
  await stop.click()
  await expect(strip.getByRole('button', { name: 'Retry stop' })).toBeEnabled()
  server.tasks = [{ ...task, state: 'completed' }]
  await expect(strip).toHaveCount(0, { timeout: 8000 })
  assert.deepEqual(server.stops, [1])
  assert.deepEqual(errors, [])
})

test('an old chat stop response cannot clear the same task id in the next chat', async t => {
  const { page, server, task, strip, stop, errors } = await backgroundChat(t)
  let release
  server.cancel = async route => {
    await new Promise(resolve => { release = resolve })
    await route.fulfill({ json: { ...task, state: 'completed' } })
  }
  await stop.click()
  await expect.poll(() => typeof release).toBe('function')
  server.tasks = [{ ...task, label: 'Analyzing another song' }]
  await page.evaluate(() => window.queueTest.router.push('/chat/2'))
  await expect(strip).toContainText('Analyzing another song')
  const response = page.waitForResponse('**/chats/1/background/bg-1/cancel')
  release()
  await (await response).finished()
  await expect(stop).toBeEnabled()
  server.cancel = route => route.fulfill({ json: { ...task, state: 'completed' } })
  await stop.click()
  await expect(strip).toHaveCount(0)
  assert.deepEqual(server.stops, [1, 2])
  assert.deepEqual(errors, [])
})

test('a reconnect reconciles the strip without resurrecting a task finished during the read', async t => {
  const { page, server, task, strip, errors } = await backgroundChat(t)
  const other = { ...task, id: 'bg-2', label: 'Checking edits' }
  server.tasks = [task, other]
  let release
  server.hold = new Promise(resolve => { release = resolve })
  const reconnect = () => page.evaluate(() => {
    const socket = window.queueTest.useWebSocket()
    socket.disconnect()
    socket.connect()
  })
  const before = server.loads
  await reconnect()
  await expect.poll(() => server.loads).toBeGreaterThan(before)
  await page.evaluate(() => window.__emitWsEvent('background_task_finished', {
    chat_id: 1, task: { id: 'bg-1', state: 'completed' },
  }))
  await expect(strip).toHaveCount(0)
  release()
  await expect(strip).toContainText(other.label)
  await expect(strip).not.toContainText(task.label)
  server.tasks = []
  await reconnect()
  await expect(strip).toHaveCount(0)
  assert.deepEqual(errors, [])
})

function queueItem(id, text, { mode = 'steer', editable = mode !== 'steer', held = false } = {}) {
  return {
    id,
    text,
    attachments: [],
    selected_media_ids: [],
    artifact_context: null,
    mode,
    steering: mode === 'steer',
    editable,
    held,
    position: 1,
  }
}

test('while the agent works, Enter steers: a pending bubble shows in the transcript, can be taken back while queued, and becomes the real message', async t => {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  await page.addInitScript(installFakeWebSocket)

  let serverQueue = []
  let queueVersion = 1
  const calls = []
  let holdNextEnqueue = null
  let nextDelete409 = false
  let failNextEnqueue = false

  await page.route('**/*', async route => {
    const req = route.request()
    const url = new URL(req.url())
    const path = url.pathname
    const method = req.method()

    if (path === '/') {
      return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div>' })
    }
    if (/^\/api\/chats\/\d+$/.test(path)) {
      return route.fulfill({
        json: { id: Number(path.split('/').pop()), name: 'Steer test', model_slug: 'test', generation_settings: {} },
      })
    }
    if (path.endsWith('/plan-status')) {
      return route.fulfill({ json: { has_plan: true, status: 'running', is_stale: false } })
    }
    if (path.endsWith('/background')) {
      return route.fulfill({ json: { tasks: [], foreground: { counts: { generating: 0, queued: 0, preparing: 0, waiting: 0 } } } })
    }
    if (/\/(restart|steer|order)$/.test(path)) {
      calls.push({ op: 'unexpected', path, method })
      return route.fulfill({ status: 500, json: { detail: 'unexpected' } })
    }
    const queueItemMatch = path.match(/^\/api\/chats\/\d+\/queue\/([^/]+)$/)
    if (queueItemMatch && method === 'DELETE') {
      const id = decodeURIComponent(queueItemMatch[1])
      calls.push(url.searchParams.get('recall') ? { op: 'delete', id, recall: true } : { op: 'delete', id })
      if (nextDelete409) {
        nextDelete409 = false
        serverQueue = serverQueue.filter(i => i.id !== id)
        queueVersion += 1
        return route.fulfill({ status: 409, json: { detail: 'Queued message has already been picked up' } })
      }
      const deleted = serverQueue.find(i => i.id === id)
      serverQueue = serverQueue.filter(i => i.id !== id)
      queueVersion += 1
      return route.fulfill({ json: { deleted, items: serverQueue, queue_version: queueVersion } })
    }
    if (queueItemMatch) {
      calls.push({ op: 'unexpected', path, method })
      return route.fulfill({ status: 500, json: { detail: 'unexpected' } })
    }
    if (path.endsWith('/queue')) {
      if (method === 'GET') {
        return route.fulfill({ json: { items: serverQueue, queue_version: queueVersion } })
      }
      if (method === 'POST') {
        const body = req.postDataJSON()
        calls.push({ op: 'enqueue', mode: body.mode, id: body.input_uid, text: body.message_text })
        if (failNextEnqueue) {
          failNextEnqueue = false
          return route.fulfill({ status: 409, json: { detail: 'Chat is no longer active' } })
        }
        const respond = () => {
          const item = queueItem(body.input_uid, body.message_text)
          serverQueue = [...serverQueue, item]
          queueVersion += 1
          return route.fulfill({ json: { status: 'steered', item, items: serverQueue, queue_version: queueVersion } })
        }
        if (holdNextEnqueue === 'arm') {
          return new Promise(resolve => { holdNextEnqueue = () => { holdNextEnqueue = null; resolve(respond()) } })
        }
        return respond()
      }
    }
    if (path.endsWith('/items')) {
      return route.fulfill({
        json: {
          items: [{ id: 100, chat_id: 1, item_type: 'user_message', message_text: 'Make a poster', item_metadata: {}, created_at: '2026-12-08T12:00:00' }],
          has_more: false,
        },
      })
    }
    if (path === '/api/models/available') return route.fulfill({ json: MODELS })
    if (path.includes('skills') || path.includes('markers')) return route.fulfill({ json: [] })
    return route.fulfill({ json: {} })
  })

  async function boot() {
    await page.goto('http://chat-queue.test/')
    await page.addScriptTag({ content: bundle })
    await expect.poll(() => page.evaluate(() => window.chatQueueView?.modelsFetched.value)).toBe(true)
    await page.evaluate(async () => {
      window.queueTest.useWebSocket().connect()
      window.chatQueueView.agentRunning.value = true
      await window.chatQueueView.loadQueue()
    })
  }

  await boot()
  const textarea = page.locator('textarea.chat-input-textarea')
  const pending = page.locator('[data-pending-message]')

  // 1. Working with an empty box: no hint line, no Restart/Steer/Queue, just Stop.
  await expect(page.getByRole('button', { name: 'Stop', exact: true })).toBeVisible()
  await expect(page.locator('[data-composer-context]')).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Send', exact: true })).toHaveCount(0)
  await expect(page.getByRole('button', { name: /^(Restart|Steer|Queue)$/ })).toHaveCount(0)
  await expect(page.locator('[data-chat-queue]')).toHaveCount(0)

  // 2. Typing shows the ordinary send button next to Stop, still no hint line.
  await textarea.fill('Make it blue')
  await expect(page.getByRole('button', { name: 'Send', exact: true })).toBeVisible()
  await expect(page.locator('[data-composer-context]')).toHaveCount(0)

  // 3. Enter steers, and the bubble shows before the server answers.
  holdNextEnqueue = 'arm'
  await textarea.press('Enter')
  await expect(textarea).toHaveValue('')
  await expect(pending).toHaveCount(1)
  await expect(pending.first()).toContainText('Make it blue')
  // It sits at the bottom of the transcript, after the conversation so far.
  assert.equal(await page.evaluate(() => {
    const bubble = document.querySelector('[data-pending-message]')
    const last = document.querySelector('[data-item-id="100"]')
    return Boolean(last && bubble && (last.compareDocumentPosition(bubble) & Node.DOCUMENT_POSITION_FOLLOWING))
  }), true)
  // A steer goes straight into the running turn, so it can't be taken back.
  await expect(pending.first().locator('[data-pending-retract]')).toHaveCount(0)
  await expect.poll(() => typeof holdNextEnqueue === 'function').toBe(true)
  const steer = calls.at(-1)
  assert.equal(steer.op, 'enqueue')
  assert.equal(steer.mode, 'steer')
  assert.match(steer.id, /^q-[0-9a-f]{32}$/)
  holdNextEnqueue()
  // The server's copy (same id) replaces the local one: still exactly one bubble.
  await expect.poll(() => page.evaluate(() => window.chatQueueView.messageQueue.value.length)).toBe(1)
  await expect(pending).toHaveCount(1)
  await expect(pending.first()).toHaveAttribute('data-pending-id', steer.id)

  // 4. Alt+Enter and Shift+Alt+Enter are no longer special; the send button steers too.
  await textarea.fill('Also add a border')
  await textarea.press('Shift+Alt+Enter')
  await textarea.press('Alt+Enter')
  assert.equal(calls.filter(c => c.op === 'enqueue').length, 1)
  await textarea.fill('Also add a border')
  await page.getByRole('button', { name: 'Send', exact: true }).click()
  await expect(pending).toHaveCount(2)
  await expect(textarea).toHaveValue('')
  assert.equal(calls.at(-1).mode, 'steer')

  // 5. Pending items survive a reload (they live on the server).
  await boot()
  await expect(pending).toHaveCount(2)
  await expect(pending.nth(0)).toContainText('Make it blue')
  await expect(pending.nth(1)).toContainText('Also add a border')

  // 6. The agent takes the first in: the bubble becomes the real, solid message.
  await page.evaluate(id => {
    window.__emitWsEvent('chat_item_created', {
      chat_id: 1,
      item: { id: 101, chat_id: 1, item_type: 'user_message', message_text: 'Make it blue', item_metadata: { steer_id: id }, created_at: '2026-12-08T12:01:00' },
    })
  }, steer.id)
  await expect(pending).toHaveCount(1)
  await expect(pending.first()).toContainText('Also add a border')
  await expect(page.locator('[data-item-id="101"]')).toContainText('Make it blue')
  await expect(page.getByText('Make it blue', { exact: true })).toHaveCount(1)
  // A queue snapshot that still lists it (older than the transcript) doesn't bring it back.
  await page.evaluate(() => window.chatQueueView.loadQueue())
  await expect.poll(() => page.evaluate(() => window.chatQueueView.messageQueue.value.length)).toBe(2)
  await expect(pending).toHaveCount(1)
  await expect(page.getByText('Make it blue', { exact: true })).toHaveCount(1)
  serverQueue = serverQueue.filter(i => i.id !== steer.id)
  queueVersion += 1
  await page.evaluate(() => window.chatQueueView.loadQueue())

  // 6b. A steer the server refuses: its bubble goes and the text returns to the composer.
  failNextEnqueue = true
  await textarea.fill('This one fails')
  await textarea.press('Enter')
  await expect.poll(() => calls.at(-1).text).toBe('This one fails')
  await expect(textarea).toHaveValue('This one fails')
  await expect(pending).toHaveCount(1)
  await expect(page.getByText('This one fails', { exact: true })).toHaveCount(0)
  await textarea.fill('')

  // 7. Queued follow-ups an older client left show as pending bubbles too, and
  //    those can be taken back with the ×.
  serverQueue = [...serverQueue, queueItem('q-legacy', 'Then make a square version', { mode: 'queue' })]
  queueVersion += 1
  await page.evaluate(() => window.chatQueueView.loadQueue())
  await expect(pending).toHaveCount(2)
  const legacy = page.locator('[data-pending-id="q-legacy"]')
  await expect(legacy).toContainText('Then make a square version')
  await legacy.locator('[data-pending-retract]').click()
  await expect(legacy).toHaveCount(0)
  assert.deepEqual(calls.at(-1), { op: 'delete', id: 'q-legacy' })

  // 8. Taken back too late (the agent already has it): the bubble follows the server.
  serverQueue = [...serverQueue, queueItem('q-late', 'Too late to take back', { mode: 'queue' })]
  queueVersion += 1
  await page.evaluate(() => window.chatQueueView.loadQueue())
  await expect(page.locator('[data-pending-id="q-late"]')).toHaveCount(1)
  nextDelete409 = true
  await page.locator('[data-pending-id="q-late"] [data-pending-retract]').click()
  await expect(page.locator('[data-pending-id="q-late"]')).toHaveCount(0)
  assert.deepEqual(calls.at(-1), { op: 'delete', id: 'q-late' })

  // 8b. A follow-up a Stop paused never goes out on its own: its × puts it back
  //     in the composer (recalled on the server) to send again.
  serverQueue = [...serverQueue, queueItem('q-held', 'Paused by Stop', { mode: 'queue', held: true })]
  queueVersion += 1
  await page.evaluate(() => window.chatQueueView.loadQueue())
  const held = page.locator('[data-pending-id="q-held"]')
  await expect(held).toContainText('Paused by Stop')
  await held.locator('[data-pending-retract]').click()
  await expect(held).toHaveCount(0)
  assert.deepEqual(calls.at(-1), { op: 'delete', id: 'q-held', recall: true })
  await expect(textarea).toHaveValue('Paused by Stop')
  await textarea.fill('')

  // Permanent deletion refreshes pending attachments and replay skips both
  // in-memory deletion markers and persisted tombstones.
  serverQueue[0].attachments = [{ media_id: 11, filename: 'old.png' }]
  queueVersion += 1
  await page.evaluate(() => window.chatQueueView.loadQueue())
  const attachments = () => page.evaluate(() => window.chatQueueView.messageQueue.value[0]?.attachments)
  await expect.poll(attachments).toHaveLength(1)
  serverQueue[0].attachments = []
  queueVersion += 1
  await page.evaluate(() => window.__emitWsEvent('media_permanently_deleted', { count: 501 }))
  await expect.poll(attachments).toHaveLength(0)
  assert.deepEqual(await page.evaluate(() => window.chatQueueView.replayAttachments({
    item_metadata: { attachments: [{ media_id: 11, deleted: true }, { deleted: true }, { media_id: 12 }] },
  })), [{ media_id: 12 }])

  // 9. The dock showing the same chat shows the same pending bubbles.
  await page.evaluate(() => window.queueTest.setDockChatId(1))
  await expect.poll(() => page.evaluate(() => window.chatDockView?.modelsFetched.value)).toBe(true)
  await expect(page.locator('[data-dock-host] [data-pending-message]')).toHaveCount(1)
  await expect(page.locator('[data-dock-host] [data-pending-message]')).toContainText('Also add a border')

  assert.deepEqual(calls.filter(c => c.op === 'unexpected'), [])
  assert.deepEqual(errors, [])
})

test('a failed steer and a paused follow-up whose recall response is lost both come back to the right composer, exactly once', async t => {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  const errors = []
  page.on('pageerror', e => errors.push(String(e)))
  await page.addInitScript(installFakeWebSocket)

  let releaseEnqueue = null
  let serverQueue = []
  let queueVersion = 1
  const itemStates = new Map()
  const deletes = []
  await page.route('**/*', async route => {
    const req = route.request()
    const url = new URL(req.url())
    const path = url.pathname
    const method = req.method()
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: '<!doctype html><div id="app"></div>' })
    if (path === '/api/profiles') {
      return route.fulfill({
        json: {
          profiles: [
            { id: 'profileA', name: 'Profile A', db_guid: 'db-guid-a', has_pin: false },
            { id: 'profileB', name: 'Profile B', db_guid: 'db-guid-b', has_pin: false },
          ],
        },
      })
    }
    if (path === '/api/workspace/ops') return route.fulfill({ json: { ok: true, results: [] } })
    if (path === '/api/chats/1') return route.fulfill({ json: { id: 1, name: 'Chat 1', model_slug: 'test', generation_settings: {} } })
    if (path.endsWith('/plan-status')) return route.fulfill({ json: { has_plan: true, status: 'running', is_stale: false } })
    if (path === '/api/chats/1/queue' && method === 'POST') {
      return new Promise(resolve => {
        releaseEnqueue = () => resolve(route.fulfill({ status: 409, json: { detail: 'Chat is no longer active' } }))
      })
    }
    const itemMatch = path.match(/^\/api\/chats\/1\/queue\/([^/]+)$/)
    if (itemMatch && method === 'DELETE') {
      // The server commits the recall, but the response never arrives.
      const id = decodeURIComponent(itemMatch[1])
      deletes.push({ id, recall: url.searchParams.get('recall'), token: url.searchParams.get('recall_token') })
      serverQueue = serverQueue.filter(i => i.id !== id)
      queueVersion += 1
      itemStates.set(id, { state: 'recalled', recall_token: url.searchParams.get('recall_token') })
      return new Promise(() => {})
    }
    if (path === '/api/chats/1/queue') {
      const body = { items: serverQueue, queue_version: queueVersion }
      const checkIds = url.searchParams.get('check_ids')
      if (checkIds) {
        body.item_states = Object.fromEntries(checkIds.split(',').map(id => [id, itemStates.get(id) || { state: 'queued' }]))
      }
      return route.fulfill({ json: body })
    }
    if (path.endsWith('/items')) return route.fulfill({ json: { items: [], has_more: false } })
    if (path === '/api/models/available') return route.fulfill({ json: MODELS })
    if (path.includes('skills') || path.includes('markers')) return route.fulfill({ json: [] })
    return route.fulfill({ json: {} })
  })

  async function bootProfile(profileId) {
    await page.goto('http://chat-queue.test/')
    await page.evaluate(pid => { localStorage.setItem('profileId', pid) }, profileId)
    await page.addScriptTag({ content: bundle })
    await expect.poll(() => page.evaluate(() => window.chatQueueView?.modelsFetched.value)).toBe(true)
    await page.evaluate(async pid => {
      await window.queueTest.useProfile().loadProfiles()
      window.queueTest.beginHydration()
      window.queueTest.installSnapshot({ docs: [] }, pid, true)
      window.chatQueueView.agentRunning.value = true
      await window.chatQueueView.loadQueue()
    }, profileId)
  }

  await bootProfile('profileA')
  const textarea = page.locator('textarea.chat-input-textarea')
  await textarea.fill('Steer with ref')
  await page.evaluate(() => {
    window.queueTest.useFlowReferences(1).add({ kind: 'equation', refKey: 'eq:alpha', label: 'Alpha Step' })
  })
  await textarea.press('Enter')
  await expect(page.locator('[data-pending-message]')).toHaveCount(1)
  await expect.poll(() => typeof releaseEnqueue === 'function').toBe(true)

  // Switch to Profile B while the steer is in flight; then it fails.
  await page.evaluate(() => {
    window.queueTest.detachProfile()
    window.queueTest.setCurrentProfileId('profileB', { report: false })
    window.queueTest.beginHydration()
    window.queueTest.installSnapshot({ docs: [] }, 'profileB', true)
  })
  releaseEnqueue()
  await page.waitForTimeout(50)

  // Nothing leaks into Profile B, and the failed bubble is gone.
  assert.equal(await page.evaluate(() => window.queueTest.useFlowReferences(1).items.value.length), 0)
  assert.equal(await page.evaluate(() => window.chatQueueView.messageInput.value), '')
  await expect(page.locator('[data-pending-message]')).toHaveCount(0)

  // Back in Profile A, the text and the flow reference return to the composer.
  await bootProfile('profileA')
  await expect(textarea).toHaveValue('Steer with ref')
  assert.deepEqual(
    await page.evaluate(() => window.queueTest.useFlowReferences(1).items.value.map(r => r.refKey)),
    ['eq:alpha'],
  )
  await textarea.fill('')

  // A follow-up paused by Stop: its × recalls it. The server commits the recall
  // but the response is lost; after a reload it comes back to the composer once.
  serverQueue = [{
    id: 'q-paused', text: 'Paused follow-up', attachments: [], selected_media_ids: [], artifact_context: null,
    mode: 'queue', steering: false, editable: true, held: true, position: 1,
  }]
  queueVersion += 1
  await page.evaluate(() => window.chatQueueView.loadQueue())
  await page.locator('[data-pending-id="q-paused"] [data-pending-retract]').click()
  await expect.poll(() => deletes.length).toBe(1)
  assert.equal(deletes[0].recall, '1')
  assert.ok(deletes[0].token)
  await bootProfile('profileA')
  await expect(textarea).toHaveValue('Paused follow-up')
  await expect(page.locator('[data-pending-message]')).toHaveCount(0)
  // Exactly once: later queue loads and WS confirmations don't add it again.
  await page.evaluate(() => window.chatQueueView.loadQueue())
  await page.evaluate(token => {
    window.queueTest.useWebSocket().connect()
    window.__emitWsEvent('chat_queue_updated', { chat_id: 1, items: [], queue_version: 99, recalled_id: 'q-paused', recall_token: token })
  }, deletes[0].token)
  await page.waitForTimeout(100)
  await expect(textarea).toHaveValue('Paused follow-up')
  assert.deepEqual(errors, [])
})

test('agent mentions, live assignments, separate composers and phone navigation', async t => {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  await page.addInitScript(installFakeWebSocket)
  const agent = { task_id: 41, child_chat_id: 2, requester_id: 1, name: 'Color study', model: 'lab:opus', status: 'working' }
  let agents = []
  const sent = []
  await page.route('**/*', route => {
    const req = route.request()
    const path = new URL(req.url()).pathname
    const id = Number(path.split('/')[3])
    const reply = json => route.fulfill({ json })
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div>' })
    if (/^\/api\/chats\/\d+$/.test(path)) return reply({ id, name: id === 1 ? 'Cover design' : agent.name, model_slug: id === 1 ? 'test' : agent.model })
    if (path === '/api/chats/1/agents/41/stop' && req.method() === 'POST') {
      agents = [{ ...agent, status: 'cancelled', finished_at: '2026-12-02T11:30:00' }]
      return reply(agents[0])
    }
    if (path.endsWith('/agents')) return reply(id === 1 ? { agents } : { parent: { id: 1, name: 'Cover design' }, agents: [] })
    if (path.endsWith('/items')) {
      if (req.method() === 'POST') {
        sent.push([id, req.postDataJSON().message_text])
        return reply({ id: 73, chat_id: id, ...req.postDataJSON() })
      }
      const message = id === 1
        ? { message_text: 'hidden report data', item_metadata: { agent_notice: { chat_id: 2, name: agent.name, status: 'completed' } } }
        : { message_text: 'Find a palette', item_metadata: { agent_from: 1 } }
      return reply({ items: [{ id: 10 + id, chat_id: id, item_type: 'user_message', ...message, created_at: '2026-12-02T11:30:00' }], has_more: false })
    }
    if (path === '/api/models/available') return reply({ ...MODELS, models: [...MODELS.models,
      { slug: 'lab:opus', name: 'Opus', provider_name: 'Lab', available: true, selectable: true, source: 'provider' }] })
    if (path.includes('skills') || path.includes('markers')) return reply([])
    return reply({})
  })
  await page.goto('http://chat-queue.test/')
  await page.addScriptTag({ content: bundle })
  await expect.poll(() => page.evaluate(() => window.chatQueueView?.modelsFetched.value)).toBe(true)
  await page.evaluate(() => window.queueTest.useWebSocket().connect())
  const parent = page.locator('textarea.chat-input-textarea').first()
  await expect(page.locator('[data-agent-notice]')).toContainText('Color study')
  await expect(page.getByText('hidden report data')).toHaveCount(0)
  await parent.fill('Ask @opus')
  await expect(page.getByRole('option', { name: /Opus/ })).toBeVisible()
  await parent.press('Enter')
  await expect(parent).toHaveValue('Ask @model:lab:opus ')
  assert.deepEqual(sent, [])
  agents = [agent]
  await page.evaluate(() => window.__emitWsEvent('chat_agents_changed', { chat_id: 2, parent_chat_id: 1, requester_id: 1 }))
  const bar = page.locator('[data-chat-agents]')
  await bar.getByRole('button', { name: /1 agent/ }).click()
  await bar.locator('[data-agent-id="2"]').click()
  const panel = page.getByRole('complementary', { name: 'Agent chat' })
  await expect(panel.getByText('Find a palette')).toBeVisible()
  await expect(panel.getByText('From Cover design')).toBeVisible()
  const child = panel.locator('textarea.chat-input-textarea')
  await child.press('ArrowUp')
  await expect(child).toHaveValue('')
  await child.fill('Try the cooler version')
  await child.press('Enter')
  await expect.poll(() => sent).toEqual([[2, 'Try the cooler version']])
  await expect(parent).toHaveValue('Ask @model:lab:opus ')
  await panel.getByRole('button', { name: 'Close agent panel' }).click()
  await bar.getByRole('button', { name: 'Stop Color study' }).click()
  await expect(bar.locator('[data-agent-id="2"]')).toContainText('Stopped')
  await page.setViewportSize({ width: 390, height: 844 })
  await expect(page.locator('html')).toHaveAttribute('data-viewport', 'compact')
  await bar.locator('[data-agent-id="2"]').click()
  await expect(panel).toHaveCount(0)
  await page.getByRole('button', { name: 'Parent · Cover design' }).click()
  await expect(parent).toHaveValue('Ask @model:lab:opus ')
  assert.deepEqual(errors, [])
})
