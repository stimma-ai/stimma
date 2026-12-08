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
        'const __viewHandle = { docked: Boolean(props.docked), agentRunning, messageInput, messageQueue, modelsFetched, followupMode, loadQueue }; window.chatQueueViews = window.chatQueueViews || []; window.chatQueueViews.push(__viewHandle); if (!props.docked) window.chatQueueView = __viewHandle; else window.chatDockView = __viewHandle; defineExpose({})\n</script>',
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

test('persisted queue survives reload, reorders, edits, Alt+Up recalls, respects follow-up mode, and restarts cleanly', async t => {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  const errors = []
  page.on('pageerror', error => errors.push(error.message))

  let followupPref = 'steer'
  let nextSeq = 1
  let serverQueue = []
  const calls = []
  let forceNextDelete409 = false
  let forceNextRestart409 = false

  await page.route('**/*', async route => {
    const req = route.request()
    const url = new URL(req.url())
    const path = url.pathname
    const method = req.method()

    if (path === '/') {
      return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div>' })
    }
    if (path === '/api/preferences/chat_followup_mode') {
      if (method === 'PUT') {
        const body = req.postDataJSON()
        followupPref = body?.mode === 'queue' ? 'queue' : 'steer'
        return route.fulfill({ json: { status: 'saved', key: 'chat_followup_mode' } })
      }
      return route.fulfill({ json: { key: 'chat_followup_mode', value: { mode: followupPref } } })
    }
    if (/^\/api\/chats\/\d+$/.test(path)) {
      return route.fulfill({
        json: { id: Number(path.split('/').pop()), name: 'Queue test', model_slug: 'test', generation_settings: {} },
      })
    }
    if (path.endsWith('/plan-status')) {
      return route.fulfill({ json: { has_plan: true, status: 'running', is_stale: false } })
    }
    if (path.endsWith('/background')) {
      return route.fulfill({ json: { tasks: [], foreground: { counts: { generating: 0, queued: 0, preparing: 0, waiting: 0 } } } })
    }
    if (path.endsWith('/queue/order') && method === 'PUT') {
      const { ids } = req.postDataJSON()
      calls.push({ op: 'reorder', ids })
      const byId = new Map(serverQueue.map(i => [i.id, i]))
      const steering = serverQueue.filter(i => !i.editable)
      serverQueue = [...steering, ...ids.map(id => byId.get(id)).filter(Boolean)]
      return route.fulfill({ json: { items: serverQueue } })
    }
    const queueItemRestart = path.match(/^\/api\/chats\/\d+\/queue\/([^/]+)\/restart$/)
    if (queueItemRestart && method === 'POST') {
      const id = decodeURIComponent(queueItemRestart[1])
      calls.push({ op: 'restart_queued', id })
      serverQueue = serverQueue.filter(i => i.id !== id)
      return route.fulfill({ json: { item: { id: 901, item_type: 'user_message' }, items: serverQueue, interrupted: true } })
    }
    const queueItemSteer = path.match(/^\/api\/chats\/\d+\/queue\/([^/]+)\/steer$/)
    if (queueItemSteer && method === 'POST') {
      const id = decodeURIComponent(queueItemSteer[1])
      calls.push({ op: 'steer_queued', id })
      serverQueue = serverQueue.map(i => (i.id === id ? { ...i, mode: 'steer', steering: true, editable: false } : i))
      return route.fulfill({ json: { status: 'steered', items: serverQueue } })
    }
    const queueItemMatch = path.match(/^\/api\/chats\/\d+\/queue\/([^/]+)$/)
    if (queueItemMatch) {
      const id = decodeURIComponent(queueItemMatch[1])
      if (method === 'PATCH') {
        const body = req.postDataJSON()
        calls.push({ op: 'edit', id, text: body.message_text })
        serverQueue = serverQueue.map(i => (i.id === id ? { ...i, text: body.message_text } : i))
        const item = serverQueue.find(i => i.id === id)
        return route.fulfill({ json: { item, items: serverQueue } })
      }
      if (method === 'DELETE') {
        if (forceNextDelete409) {
          forceNextDelete409 = false
          serverQueue = serverQueue.filter(i => i.id !== id)
          return route.fulfill({ status: 409, json: { detail: 'already picked up' } })
        }
        const deleted = serverQueue.find(i => i.id === id)
        calls.push({ op: 'delete', id })
        serverQueue = serverQueue.filter(i => i.id !== id)
        return route.fulfill({ json: { deleted, items: serverQueue } })
      }
    }
    if (path.endsWith('/queue')) {
      if (method === 'GET') {
        return route.fulfill({ json: { items: serverQueue } })
      }
      if (method === 'POST') {
        const body = req.postDataJSON()
        const id = `q-${nextSeq++}`
        const isSteer = body.mode === 'steer'
        const item = {
          id,
          text: body.message_text,
          attachments: body.attachments || [],
          selected_media_ids: body.selected_media_ids || [],
          artifact_context: body.artifact_context || null,
          mode: isSteer ? 'steer' : 'queue',
          steering: isSteer,
          editable: !isSteer,
          held: false,
          position: nextSeq,
        }
        calls.push({
          op: 'enqueue',
          mode: body.mode,
          text: body.message_text,
          selected_media_ids: body.selected_media_ids || [],
          artifact_context: body.artifact_context || null,
        })
        serverQueue = [...serverQueue, item]
        return route.fulfill({ json: { status: isSteer ? 'steered' : 'queued', item, items: serverQueue } })
      }
    }
    if (path.endsWith('/restart') && method === 'POST') {
      const body = req.postDataJSON()
      if (forceNextRestart409) {
        forceNextRestart409 = false
        calls.push({ op: 'restart_composer_409', text: body.message_text })
        return route.fulfill({ status: 409, json: { detail: 'Restart cancelled because the chat was stopped' } })
      }
      calls.push({
        op: 'restart_composer',
        text: body.message_text,
        selected_media_ids: body.selected_media_ids || [],
        artifact_context: body.artifact_context || null,
      })
      return route.fulfill({ json: { item: { id: 900, item_type: 'user_message' }, items: serverQueue, interrupted: true } })
    }
    if (path.endsWith('/items')) {
      return route.fulfill({ json: { items: [], has_more: false } })
    }
    if (path === '/api/models/available') {
      return route.fulfill({
        json: {
          models: [{ slug: 'test', name: 'Test', available: true, selectable: true, source: 'endpoint' }],
          global_default: 'test',
          cloud_status: 'available',
          llm_configured: true,
        },
      })
    }
    if (path.includes('skills') || path.includes('markers')) {
      return route.fulfill({ json: [] })
    }
    return route.fulfill({ json: {} })
  })

  async function boot() {
    await page.goto('http://chat-queue.test/')
    await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
    await expect.poll(() => page.evaluate(() => window.chatQueueView?.modelsFetched.value)).toBe(true)
    await page.evaluate(() => { window.chatQueueView.agentRunning.value = true })
  }

  await boot()

  // 1. Default mode is Steer: hint says "Enter to steer", Alt+Enter inverts to queue.
  await expect(page.locator('[data-composer-context]')).toContainText('Enter to steer')
  const textarea = page.locator('textarea.chat-input-textarea')
  await textarea.fill('First queued via Alt+Enter')
  await expect(page.locator('[data-composer-followup]')).toHaveText('Steer')
  await textarea.press('Alt+Enter')
  await expect(page.locator('[data-queue-item]')).toHaveCount(1)
  assert.equal(calls.at(-1).mode, 'queue')

  // 2. Switch default follow-up mode to Queue: hint flips, plain Enter queues, Alt+Enter steers.
  await page.evaluate(() => window.queueTest.setFollowupMode('queue'))
  await expect(page.locator('[data-composer-context]')).toContainText('Enter to queue')
  await textarea.fill('Second queued via Enter')
  await expect(page.locator('[data-composer-followup]')).toHaveText('Queue')
  await textarea.press('Enter')
  await expect(page.locator('[data-queue-item]')).toHaveCount(2)
  assert.equal(calls.at(-1).mode, 'queue')

  await textarea.fill('Third queued')
  await textarea.press('Enter')
  await expect(page.locator('[data-queue-item]')).toHaveCount(3)
  // Attach selected_media_ids and artifact_context on the server-side third queued item (S5).
  serverQueue[2] = {
    ...serverQueue[2],
    selected_media_ids: [42, 99],
    artifact_context: { asset_id: 7, revision_id: 11, revision_number: 2 },
  }

  // 3. Reload page -> server-persisted queue survives intact!
  await boot()
  await expect(page.locator('[data-queue-item]')).toHaveCount(3)
  await expect(page.locator('[data-queue-item]').nth(0)).toContainText('First queued via Alt+Enter')
  await expect(page.locator('[data-queue-item]').nth(2)).toContainText('Third queued')

  // 4. Reorder queued items via move-up button (move item 2 up above item 1).
  await page.locator('[data-queue-item]').nth(1).locator('[data-queue-move-up]').click()
  await expect(page.locator('[data-queue-item]').nth(0)).toContainText('Second queued via Enter')
  await expect(page.locator('[data-queue-item]').nth(1)).toContainText('First queued via Alt+Enter')
  assert.equal(calls.at(-1).op, 'reorder')

  // 5. Multiline inline edit item 0 with Shift+Enter preserves newline and saves with Enter (S9).
  await page.locator('[data-queue-item]').nth(0).locator('[data-queue-edit]').click()
  const editInput = page.locator('[data-queue-edit-input]')
  await editInput.fill('Second line 1')
  await editInput.press('Shift+Enter')
  await editInput.type('Second line 2')
  await editInput.press('Enter')
  await expect(page.locator('[data-queue-item]').nth(0)).toContainText('Second line 1')
  assert.equal(calls.at(-1).op, 'edit')
  assert.equal(calls.at(-1).text, 'Second line 1\nSecond line 2')

  // 6. Alt+Up recalls the latest editable queued message ("Third queued") with selected_media_ids + artifact_context (S5).
  await textarea.click()
  await textarea.press('Alt+ArrowUp')
  await expect(page.locator('[data-queue-item]')).toHaveCount(2)
  await expect(textarea).toHaveValue('Third queued')

  // 7a. Composer restart rejected with 409 restores the draft (including recalled context) instead of discarding it (S4).
  forceNextRestart409 = true
  await page.locator('[data-composer-restart]').click()
  await expect.poll(() => calls.some(c => c.op === 'restart_composer_409' && c.text === 'Third queued')).toBe(true)
  await expect(textarea).toHaveValue('Third queued')

  // 7b. Retry composer restart -> succeeds and carries recalled selected_media_ids + artifact_context (S4 + S5).
  await page.locator('[data-composer-restart]').click()
  await expect.poll(() => calls.some(c => c.op === 'restart_composer' && c.text === 'Third queued')).toBe(true)
  const restartCall = calls.findLast(c => c.op === 'restart_composer')
  assert.deepEqual(restartCall.selected_media_ids, [42, 99])
  assert.deepEqual(restartCall.artifact_context, { asset_id: 7, revision_id: 11, revision_number: 2 })
  await expect(textarea).toHaveValue('')
  await expect(page.locator('[data-queue-item]')).toHaveCount(2)

  // 8. Single-action Restart directly from a queued item.
  await page.locator('[data-queue-item]').nth(0).locator('[data-queue-restart]').click()
  await expect.poll(() => calls.some(c => c.op === 'restart_queued')).toBe(true)
  await expect(page.locator('[data-queue-item]')).toHaveCount(1)

  // 9. 409 conflict on Alt+Up recall does not clobber composer and syncs queue from server.
  await textarea.fill('Keep my draft')
  forceNextDelete409 = true
  await textarea.press('Alt+ArrowUp')
  await expect(page.locator('[data-queue-item]')).toHaveCount(0)
  await expect(textarea).toHaveValue('Keep my draft')

  // 10. Alt+Up recall of a selection-only item (empty text, no attachments, selected_media_ids only)
  // remains sendable via composer follow-up/Enter (S5).
  await textarea.fill('')
  serverQueue = [{
    id: 'q-sel-only',
    text: '',
    attachments: [],
    selected_media_ids: [77],
    artifact_context: null,
    mode: 'queue',
    steering: false,
    editable: true,
    held: false,
    position: 99,
  }]
  await page.evaluate(() => {
    window.chatQueueView.messageQueue.value = [{
      id: 'q-sel-only',
      text: '',
      attachments: [],
      selected_media_ids: [77],
      artifact_context: null,
      mode: 'queue',
      steering: false,
      editable: true,
      held: false,
      position: 99,
    }]
  })
  await textarea.click()
  await textarea.press('Alt+ArrowUp')
  await expect(page.locator('[data-queue-item]')).toHaveCount(0)
  await expect(page.locator('[data-composer-followup]')).toBeVisible()
  await textarea.press('Enter')
  await expect(page.locator('[data-queue-item]')).toHaveCount(1)
  assert.deepEqual(calls.at(-1).selected_media_ids, [77])

  assert.deepEqual(errors, [])
})

test('Alt+Up recall and submission rollback survive profile switches, pre-hydration return, mid-DELETE reload races, and dual-view dock sharing', async t => {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  const errors = []
  page.on('pageerror', e => errors.push(String(e)))

  await page.addInitScript(() => {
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
  })

  let serverQueueA = [{
    id: 'q-a1',
    text: 'Recalled from A',
    attachments: [],
    selected_media_ids: [15],
    artifact_context: null,
    mode: 'queue',
    steering: false,
    editable: true,
    held: false,
    position: 1,
  }]
  const serverItemStatesA = new Map([['q-a1', { state: 'queued' }]])
  let serverQueueVersionA = 10
  let releasePendingDelete = null
  let hangNextDeleteAfterCommit = false
  let holdNextDeleteBeforeCommit = null
  let failNextDeleteAfterCommitStatus = 0
  let chatTrashed = false
  let releasePendingFgCount = null

  await page.route('**/*', async route => {
    const req = route.request()
    const url = new URL(req.url())
    const path = url.pathname
    const method = req.method()
    if (path === '/') {
      return route.fulfill({ contentType: 'text/html', body: '<!doctype html><div id="app"></div>' })
    }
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
    if (path === '/api/workspace/ops') {
      return route.fulfill({ json: { ok: true, results: [] } })
    }
    if (path === '/api/preferences/chat_followup_mode') {
      return route.fulfill({ json: { key: 'chat_followup_mode', value: { mode: 'steer' } } })
    }
    if (path === '/api/chats/1') {
      return route.fulfill({ json: { id: 1, name: 'Chat 1', model_slug: 'test', generation_settings: {} } })
    }
    if (path.endsWith('/plan-status')) {
      return route.fulfill({ json: { has_plan: true, status: 'running', is_stale: false } })
    }
    if (path.endsWith('/background')) {
      if (releasePendingFgCount === 'arm') {
        return new Promise(resolve => {
          releasePendingFgCount = () => {
            releasePendingFgCount = null
            resolve(route.fulfill({ json: { tasks: [], foreground: { counts: { generating: 1, queued: 0, preparing: 0, waiting: 0 } } } }))
          }
        })
      }
      return route.fulfill({ json: { tasks: [], foreground: { counts: { generating: 0, queued: 0, preparing: 0, waiting: 0 } } } })
    }
    const queueItemMatch = path.match(/\/api\/chats\/1\/queue\/([^/]+)$/)
    if (queueItemMatch && method === 'DELETE') {
      const id = decodeURIComponent(queueItemMatch[1])
      const isRecall = url.searchParams.get('recall') === '1' || url.searchParams.get('recall') === 'true'
      const recallToken = url.searchParams.get('recall_token') || undefined
      if (holdNextDeleteBeforeCommit === 'arm') {
        // Simulate server NOT having committed DELETE yet when the page reloads!
        return new Promise(() => {
          holdNextDeleteBeforeCommit = () => {
            holdNextDeleteBeforeCommit = null
            serverQueueA = serverQueueA.filter(m => m.id !== id)
            serverQueueVersionA += 1
            serverItemStatesA.set(id, isRecall
              ? { state: 'recalled', ...(recallToken ? { recall_token: recallToken } : {}) }
              : { state: 'dropped' })
            return { id, recallToken, version: serverQueueVersionA }
          }
        })
      }
      if (releasePendingDelete === 'arm-before-commit') {
        return new Promise(resolve => {
          releasePendingDelete = () => {
            releasePendingDelete = null
            const removedNow = serverQueueA.find(m => m.id === id) || null
            if (!removedNow) {
              resolve(route.fulfill({ status: 404, json: { detail: 'Queued message not found' } }))
              return
            }
            serverQueueA = serverQueueA.filter(m => m.id !== id)
            serverQueueVersionA += 1
            serverItemStatesA.set(id, isRecall
              ? { state: 'recalled', ...(recallToken ? { recall_token: recallToken } : {}) }
              : { state: 'dropped' })
            resolve(route.fulfill({
              json: {
                status: 'deleted',
                deleted: removedNow,
                recalled: isRecall,
                items: serverQueueA,
                queue_version: serverQueueVersionA,
              },
            }))
          }
        })
      }
      const removed = serverQueueA.find(m => m.id === id) || null
      if (!removed) {
        return route.fulfill({ status: 404, json: { detail: 'Queued message not found' } })
      }
      serverQueueA = serverQueueA.filter(m => m.id !== id)
      serverQueueVersionA += 1
      serverItemStatesA.set(id, isRecall
        ? { state: 'recalled', ...(recallToken ? { recall_token: recallToken } : {}) }
        : { state: 'dropped' })
      if (failNextDeleteAfterCommitStatus) {
        const status = failNextDeleteAfterCommitStatus
        failNextDeleteAfterCommitStatus = 0
        return route.fulfill({ status, body: 'Bad Gateway' })
      }
      const responsePayload = {
        status: 'deleted',
        deleted: removed,
        recalled: isRecall,
        items: serverQueueA,
        queue_version: serverQueueVersionA,
      }
      if (hangNextDeleteAfterCommit) {
        hangNextDeleteAfterCommit = false
        // Server committed DELETE, but page will reload before response arrives.
        return new Promise(() => {})
      }
      if (releasePendingDelete === 'arm') {
        return new Promise(resolve => {
          releasePendingDelete = () => {
            releasePendingDelete = null
            resolve(route.fulfill({ json: responsePayload }))
          }
        })
      }
      return route.fulfill({ json: responsePayload })
    }
    if (path === '/api/chats/1/queue' && method === 'GET') {
      if (chatTrashed) {
        return route.fulfill({ status: 404, json: { detail: 'Chat not found' } })
      }
      const checkIdsParam = url.searchParams.get('check_ids')
      const body = { items: serverQueueA, queue_version: serverQueueVersionA }
      if (checkIdsParam) {
        const item_states = {}
        for (const uid of checkIdsParam.split(',').map(s => s.trim()).filter(Boolean)) {
          item_states[uid] = serverItemStatesA.get(uid) || { state: 'missing' }
        }
        body.item_states = item_states
      }
      return route.fulfill({ json: body })
    }
    if (path.endsWith('/items')) {
      return route.fulfill({ json: { items: [], has_more: false } })
    }
    if (path === '/api/models/available') {
      return route.fulfill({
        json: {
          models: [{ slug: 'test', name: 'Test', available: true, selectable: true, source: 'endpoint' }],
          global_default: 'test',
          cloud_status: 'available',
          llm_configured: true,
        },
      })
    }
    if (path.includes('skills') || path.includes('markers')) {
      return route.fulfill({ json: [] })
    }
    return route.fulfill({ json: {} })
  })

  async function bootProfile(profileId, serverDraftText) {
    await page.goto('http://chat-queue.test/')
    await page.evaluate(({ pid }) => {
      localStorage.setItem('profileId', pid)
    }, { pid: profileId })
    await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
    await expect.poll(() => page.evaluate(() => window.chatQueueView?.modelsFetched.value)).toBe(true)
    await page.evaluate(async ({ pid, draftText }) => {
      await window.queueTest.useProfile().loadProfiles()
      window.queueTest.beginHydration()
      const docs = draftText
        ? [{ namespace: 'kv', key: 'chat_1_draft', value: { text: draftText, attachments: [] }, rev: 1 }]
        : []
      window.queueTest.installSnapshot({ docs }, pid, true)
      window.chatQueueView.agentRunning.value = true
      await window.chatQueueView.loadQueue()
    }, { pid: profileId, draftText: serverDraftText })
  }

  // --- S12 Window A: Alt+Up DELETE resolves after switching to Profile B; switching back
  //     to Profile A (same chat ID 1) must NOT consume stash before workspace hydration. ---
  await bootProfile('profileA', 'Old draft')
  const textarea = page.locator('textarea.chat-input-textarea')
  await expect(textarea).toHaveValue('Old draft')
  await expect(page.locator('[data-queue-item]')).toHaveCount(1)

  releasePendingDelete = 'arm'
  await textarea.click()
  await textarea.press('Alt+ArrowUp')
  await expect.poll(() => typeof releasePendingDelete === 'function').toBe(true)

  // Switch to Profile B while DELETE is still in flight, then let DELETE finish.
  await page.evaluate(() => {
    window.queueTest.detachProfile()
    window.queueTest.setCurrentProfileId('profileB', { report: false })
    window.queueTest.beginHydration()
    window.queueTest.installSnapshot({ docs: [] }, 'profileB', true)
  })
  releasePendingDelete()
  await expect.poll(() => page.evaluate(() => {
    const raw = localStorage.getItem('stimma_db-guid-a_chat_1_draft_recalled')
    return raw ? JSON.parse(raw)[0]?.pendingDelete : 'missing'
  })).toBe(false)
  // Profile B composer draft stays completely untouched.
  assert.equal(await page.evaluate(() => window.chatQueueView.messageInput.value), '')

  // Begin switching back to Profile A (same numeric chat ID 1) BEFORE workspace hydrates:
  // detachProfile + setCurrentProfileId + beginHydration (hydrated = false), and open /chat/1.
  await page.evaluate(async () => {
    window.queueTest.detachProfile()
    window.queueTest.setCurrentProfileId('profileA', { report: false })
    window.queueTest.beginHydration()
    await window.queueTest.router.push('/chat/1')
  })
  // Stash must STILL be present in localStorage because Profile A workspace is not hydrated yet!
  const stashStillPresent = await page.evaluate(() =>
    localStorage.getItem('stimma_db-guid-a_chat_1_draft_recalled') !== null
  )
  assert.equal(stashStillPresent, true)

  // Now Profile A workspace hydrates with its server draft ("Old draft"):
  // stash consumes NOW, merges onto "Old draft", and persists to the workspace store!
  await page.evaluate(() => {
    window.queueTest.installSnapshot({
      docs: [{ namespace: 'kv', key: 'chat_1_draft', value: { text: 'Old draft', attachments: [] }, rev: 1 }],
    }, 'profileA', true)
  })
  assert.equal(await page.evaluate(() => window.chatQueueView.messageInput.value), 'Recalled from A\nOld draft')
  const persistedDoc = await page.evaluate(() => window.queueTest.getDoc('kv', 'chat_1_draft'))
  assert.equal(persistedDoc?.text, 'Recalled from A\nOld draft')
  const stashCleared = await page.evaluate(() =>
    localStorage.getItem('stimma_db-guid-a_chat_1_draft_recalled') === null
  )
  assert.equal(stashCleared, true)

  // --- S12 Window B: Page reloads after server commits DELETE?recall=1 but before response arrives. ---
  serverQueueA = [{
    id: 'q-reload-loss',
    text: 'Saved across reload',
    attachments: [],
    selected_media_ids: [],
    artifact_context: null,
    mode: 'queue',
    steering: false,
    editable: true,
    held: false,
    position: 2,
  }]
  serverItemStatesA.set('q-reload-loss', { state: 'queued' })
  await bootProfile('profileA', '')
  await expect(page.locator('[data-queue-item]')).toHaveCount(1)
  hangNextDeleteAfterCommit = true
  await textarea.click()
  await textarea.press('Alt+ArrowUp')
  await expect.poll(() => serverQueueA.length).toBe(0)
  // Reload immediately before DELETE response ever arrives!
  await bootProfile('profileA', '')
  await expect(page.locator('[data-queue-item]')).toHaveCount(0)
  await expect(textarea).toHaveValue('Saved across reload')

  // --- S12 Window B2 (Sol Round 5 repro): Page reloads BEFORE pre-reload DELETE?recall=1
  //     commits; new page's initial GET /queue still sees "queued", then DELETE commits! ---
  serverQueueA = [{
    id: 'q-slow-commit',
    text: 'Recovered after late commit',
    attachments: [],
    selected_media_ids: [],
    artifact_context: null,
    mode: 'queue',
    steering: false,
    editable: true,
    held: false,
    position: 3,
  }]
  serverItemStatesA.set('q-slow-commit', { state: 'queued' })
  await bootProfile('profileA', '')
  await expect(page.locator('[data-queue-item]')).toHaveCount(1)
  holdNextDeleteBeforeCommit = 'arm'
  await textarea.click()
  await textarea.press('Alt+ArrowUp')
  await expect.poll(() => typeof holdNextDeleteBeforeCommit === 'function').toBe(true)

  // Reload while DELETE?recall=1 has NOT yet committed on the server!
  await bootProfile('profileA', '')
  // Initial GET /queue still saw q-slow-commit as "queued" -> item still in queue AND journal kept!
  await expect(page.locator('[data-queue-item]')).toHaveCount(1)
  await expect(textarea).toHaveValue('')
  const pendingJournalKept = await page.evaluate(() => {
    const raw = localStorage.getItem('stimma_db-guid-a_chat_1_draft_recalled')
    return raw ? JSON.parse(raw).some(e => e.id === 'q-slow-commit' && e.pendingDelete === true) : false
  })
  assert.equal(pendingJournalKept, true)

  // Now the pre-reload DELETE?recall=1 commits on the server and broadcasts chat_queue_updated!
  const committed = holdNextDeleteBeforeCommit()
  await page.evaluate(({ id, recallToken, version }) => {
    window.queueTest.useWebSocket().connect()
    window.__emitWsEvent('chat_queue_updated', {
      chat_id: 1,
      items: [],
      queue_version: version,
      recalled_id: id,
      recall_token: recallToken,
    })
  }, committed)
  await expect(page.locator('[data-queue-item]')).toHaveCount(0)
  await expect(textarea).toHaveValue('Recovered after late commit')
  const slowCommitPersisted = await page.evaluate(() => window.queueTest.getDoc('kv', 'chat_1_draft'))
  assert.equal(slowCommitPersisted?.text, 'Recovered after late commit')

  // --- S12 Window B3: Item picked up by agent ("consumed") must NOT restore into composer. ---
  serverQueueA = [{
    id: 'q-agent-picked-up',
    text: 'Do not duplicate me',
    attachments: [],
    selected_media_ids: [],
    artifact_context: null,
    mode: 'queue',
    steering: false,
    editable: true,
    held: false,
    position: 4,
  }]
  serverItemStatesA.set('q-agent-picked-up', { state: 'queued' })
  await bootProfile('profileA', '')
  // Simulate an aborted pre-reload recall journal entry while the item stayed queued.
  await page.evaluate(() => {
    localStorage.setItem('stimma_db-guid-a_chat_1_draft_recalled', JSON.stringify([{
      id: 'q-agent-picked-up',
      text: 'Do not duplicate me',
      attachments: [],
      selected_media_ids: [],
      artifact_context: null,
      mode: 'queue',
      steering: false,
      pendingDelete: true,
      recallToken: 'tok-aborted',
    }]))
  })
  // Agent claims the item (state becomes "consumed") and broadcasts chat_queue_updated without recalled_id.
  serverQueueA = []
  serverQueueVersionA += 1
  serverItemStatesA.set('q-agent-picked-up', { state: 'consumed' })
  await page.evaluate(({ version }) => {
    window.queueTest.useWebSocket().connect()
    window.__emitWsEvent('chat_queue_updated', {
      chat_id: 1,
      items: [],
      queue_version: version,
    })
  }, { version: serverQueueVersionA })
  // Client queries check_ids -> sees "consumed" -> discards journal WITHOUT inserting into composer!
  await expect.poll(() => page.evaluate(() =>
    localStorage.getItem('stimma_db-guid-a_chat_1_draft_recalled')
  )).toBe(null)
  await expect(textarea).toHaveValue('')

  // --- S12 Window B4 (Sol Round 6 repro): Retry Alt+Up after reload while original DELETE
  //     commits mid-retry -> WS ignored while retry is in flight -> retry gets 404 ->
  //     reused recall token + post-finally item_states reconciliation recovers the message! ---
  serverQueueA = [{
    id: 'q-retry-404',
    text: 'Recovered after retry 404',
    attachments: [],
    selected_media_ids: [],
    artifact_context: null,
    mode: 'queue',
    steering: false,
    editable: true,
    held: false,
    position: 5,
  }]
  serverItemStatesA.set('q-retry-404', { state: 'queued' })
  await bootProfile('profileA', '')
  holdNextDeleteBeforeCommit = 'arm'
  await textarea.click()
  await textarea.press('Alt+ArrowUp')
  await expect.poll(() => typeof holdNextDeleteBeforeCommit === 'function').toBe(true)

  // Reload before the first DELETE commits: initial GET /queue still shows q-retry-404 as queued.
  await bootProfile('profileA', '')
  await expect(page.locator('[data-queue-item]')).toHaveCount(1)

  // User retries Alt+Up! Hold the retry before it checks serverQueueA.
  releasePendingDelete = 'arm-before-commit'
  await textarea.click()
  await textarea.press('Alt+ArrowUp')
  await expect.poll(() => typeof releasePendingDelete === 'function').toBe(true)

  // While the retry is in flight, the FIRST pre-reload DELETE commits and broadcasts WS recalled_id
  // (ignored because retry owns in-flight).
  const firstCommitted = holdNextDeleteBeforeCommit()
  await page.evaluate(({ id, recallToken, version }) => {
    window.queueTest.useWebSocket().connect()
    window.__emitWsEvent('chat_queue_updated', {
      chat_id: 1,
      items: [],
      queue_version: version,
      recalled_id: id,
      recall_token: recallToken,
    })
  }, firstCommitted)
  // Retry now hits the server and gets 404 -> finally releases in-flight & reconciles item_states!
  releasePendingDelete()
  await expect(textarea).toHaveValue('Recovered after retry 404')

  // --- S12 Window B5 (Sol Round 6 repro): 502 Bad Gateway after server committed DELETE?recall=1
  //     must keep journal and recover via post-finally item_states reconciliation! ---
  serverQueueA = [{
    id: 'q-502-after-commit',
    text: 'Recovered after 502',
    attachments: [],
    selected_media_ids: [],
    artifact_context: null,
    mode: 'queue',
    steering: false,
    editable: true,
    held: false,
    position: 6,
  }]
  serverItemStatesA.set('q-502-after-commit', { state: 'queued' })
  await bootProfile('profileA', '')
  failNextDeleteAfterCommitStatus = 502
  await textarea.click()
  await textarea.press('Alt+ArrowUp')
  await expect(textarea).toHaveValue('Recovered after 502')

  // --- S12 Window B6 (Sol Round 7 repro): Queue-level 404 while chat is temporarily in Trash
  //     must keep the pending journal so reopening after Undo still recovers the recalled item. ---
  serverQueueA = [{
    id: 'q-trash-undo',
    text: 'Survived trash and undo',
    attachments: [],
    selected_media_ids: [],
    artifact_context: null,
    mode: 'queue',
    steering: false,
    editable: true,
    held: false,
    position: 7,
  }]
  serverItemStatesA.set('q-trash-undo', { state: 'queued' })
  await bootProfile('profileA', '')
  hangNextDeleteAfterCommit = true
  await textarea.click()
  await textarea.press('Alt+ArrowUp')
  await expect.poll(() => serverQueueA.length).toBe(0)
  // Chat is moved to Trash before reload -> GET /queue returns 404 -> journal MUST stay intact!
  chatTrashed = true
  await bootProfile('profileA', '')
  const trashJournalKept = await page.evaluate(() => {
    const raw = localStorage.getItem('stimma_db-guid-a_chat_1_draft_recalled')
    return raw ? JSON.parse(raw).some(e => e.id === 'q-trash-undo' && e.pendingDelete === true) : false
  })
  assert.equal(trashJournalKept, true)
  // Undo restores the chat -> loadQueue sees state='recalled' and restores into composer!
  chatTrashed = false
  await page.evaluate(() => window.chatQueueView.loadQueue())
  await expect(textarea).toHaveValue('Survived trash and undo')

  // --- S14 (Sol Round 5 repro): Dual-mounted full ChatView + dock ChatView sharing chat 1
  //     must never double-insert recalled text when dock refreshes queue during in-flight DELETE. ---
  serverQueueA = [{
    id: 'q-dual-view',
    text: 'Insert exactly once',
    attachments: [],
    selected_media_ids: [],
    artifact_context: null,
    mode: 'queue',
    steering: false,
    editable: true,
    held: false,
    position: 5,
  }]
  serverItemStatesA.set('q-dual-view', { state: 'queued' })
  await bootProfile('profileA', '')
  await page.evaluate(() => {
    window.queueTest.setDockChatId(1)
  })
  await expect.poll(() => page.evaluate(() => window.chatDockView?.modelsFetched.value)).toBe(true)
  await page.evaluate(() => {
    window.chatDockView.agentRunning.value = true
    window.queueTest.useWebSocket().connect()
  })

  releasePendingDelete = 'arm'
  const mainTextarea = page.locator('textarea.chat-input-textarea').first()
  await mainTextarea.click()
  await mainTextarea.press('Alt+ArrowUp')
  await expect.poll(() => typeof releasePendingDelete === 'function').toBe(true)

  // Server has already committed DELETE?recall=1, while main view's HTTP response is still held!
  // Dock refreshes queue (seeing item_states: recalled) AND receives WS recalled_id event:
  // shared in-flight ownership must prevent dock from restoring while main view owns the recall.
  await page.evaluate(async ({ version }) => {
    await window.chatDockView.loadQueue()
    window.__emitWsEvent('chat_queue_updated', {
      chat_id: 1,
      items: [],
      queue_version: version,
      recalled_id: 'q-dual-view',
    })
  }, { version: serverQueueVersionA })
  assert.equal(await page.evaluate(() => window.chatQueueView.messageInput.value), '')
  assert.equal(await page.evaluate(() => window.chatDockView.messageInput.value), '')

  // Now main view's DELETE?recall=1 response arrives -> merges ONCE into the shared draft!
  releasePendingDelete()
  await expect.poll(() => page.evaluate(() => window.chatQueueView.messageInput.value)).toBe('Insert exactly once')
  // Even if dock refreshes again or receives a trailing WS event, text stays inserted ONCE.
  await page.evaluate(async ({ version }) => {
    await window.chatDockView.loadQueue()
    window.__emitWsEvent('chat_queue_updated', {
      chat_id: 1,
      items: [],
      queue_version: version,
      recalled_id: 'q-dual-view',
    })
  }, { version: serverQueueVersionA })
  assert.equal(await page.evaluate(() => window.chatQueueView.messageInput.value), 'Insert exactly once')
  assert.equal(await page.evaluate(() => window.chatDockView.messageInput.value), 'Insert exactly once')

  await page.evaluate(() => { window.queueTest.setDockChatId(null) })

  // --- S13: Pending composer restart canceled by profile switch must not leak flow refs
  //     into Profile B and must recover them in Profile A after hydration. ---
  await bootProfile('profileA', '')
  await textarea.fill('Restart with ref')
  await page.evaluate(() => {
    window.queueTest.useFlowReferences(1).add({
      kind: 'equation',
      refKey: 'eq:alpha',
      label: 'Alpha Step',
    })
  })
  releasePendingFgCount = 'arm'
  await page.locator('[data-composer-restart]').click()
  await expect.poll(() => typeof releasePendingFgCount === 'function').toBe(true)

  // Switch to Profile B while foreground lookup is in flight -> cancels pending action & calls restore().
  await page.evaluate(() => {
    window.queueTest.detachProfile()
    window.queueTest.setCurrentProfileId('profileB', { report: false })
    window.queueTest.beginHydration()
    window.queueTest.installSnapshot({ docs: [] }, 'profileB', true)
  })
  releasePendingFgCount()
  await page.waitForTimeout(50)

  // Profile B's flow reference bucket for chat 1 must stay completely empty!
  const profileBRefs = await page.evaluate(() => window.queueTest.useFlowReferences(1).items.value.length)
  assert.equal(profileBRefs, 0)
  assert.equal(await page.evaluate(() => window.chatQueueView.messageInput.value), '')

  // Return to Profile A and hydrate -> text and flow reference recover cleanly!
  await bootProfile('profileA', '')
  await expect(textarea).toHaveValue('Restart with ref')
  const profileARefKeys = await page.evaluate(() =>
    window.queueTest.useFlowReferences(1).items.value.map(r => r.refKey)
  )
  assert.deepEqual(profileARefKeys, ['eq:alpha'])

  assert.deepEqual(errors, [])
  await page.close()
})
