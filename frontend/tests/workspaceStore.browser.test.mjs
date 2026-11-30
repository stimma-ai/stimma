// The client's half of the shared workspace, in a real browser against a stub of
// the server: what it sends, what it keeps, and what it refuses to carry over.
import assert from 'node:assert/strict'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { build } from 'vite'
import vue from '@vitejs/plugin-vue'
import { chromium, expect } from '@playwright/test'

const built = await build({
  configFile: false, logLevel: 'error', plugins: [vue()],
  define: { 'process.env.NODE_ENV': '"test"' },
  build: { write: false, lib: {
    entry: fileURLToPath(new URL('./fixtures/workspaceStore.ts', import.meta.url)), name: 'WorkspaceFixture', formats: ['iife'], fileName: 'fixture',
  } },
})
const code = (Array.isArray(built) ? built : [built]).flatMap(result => result.output).find(item => item.type === 'chunk').code

const BUNDLE = 'ai.stimma.stimma.test'
const PROFILE = 'profile-abc123'
const P = `stimma_${BUNDLE}_default_${PROFILE}_`

async function fixture(t, { kind = null, local = {}, serverDocs = [] } = {}) {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  const server = { writes: [], migrations: [], reads: 0, docs: serverDocs, claimed: false, fail: false }
  await page.route('**/*', async route => {
    const url = new URL(route.request().url())
    const json = body => route.fulfill({ contentType: 'application/json', body: JSON.stringify(body) })
    if (url.pathname.endsWith('/api/workspace')) {
      server.reads += 1
      return json({ docs: server.docs, closed_tabs: [], migration: { claimed: server.claimed } })
    }
    if (url.pathname.endsWith('/api/workspace/docs')) {
      if (server.fail) return route.abort()
      const body = route.request().postDataJSON()
      server.writes.push(body)
      return json({ changes: [] })
    }
    if (url.pathname.endsWith('/api/workspace/migrate')) {
      const body = route.request().postDataJSON()
      server.migrations.push(body)
      server.claimed = true
      server.docs = body.docs.map(doc => ({ ...doc, rev: 1 }))
      return json({ applied: true, repeat: false, stats: {} })
    }
    if (url.pathname.startsWith('/api')) return json({})
    return route.fulfill({ contentType: 'text/html', body: '<html><body></body></html>' })
  })
  await page.goto('http://workspace.test/')
  await page.evaluate(({ local, BUNDLE, PROFILE, kind }) => {
    localStorage.setItem('stimma_bundle_id', BUNDLE)
    localStorage.setItem('stimma_sandbox', 'default')
    localStorage.setItem('profileId', PROFILE)
    for (const [key, value] of Object.entries(local)) localStorage.setItem(key, value)
    if (kind === 'android') window.stimmaAndroid = { postMessage() {} }
  }, { local, BUNDLE, PROFILE, kind })
  await page.addScriptTag({ content: code })
  return { page, server }
}

const activate = (page, sync = 1) => page.evaluate(sync => window.workspace.activateWorkspace({ workspace_sync: sync }), sync)
const lastOps = server => server.writes.at(-1)?.ops

test('a server without a workspace leaves everything in local storage', async t => {
  const { page, server } = await fixture(t, { local: { [`${P}lora_show_raw`]: 'true' } })
  await activate(page, 0)
  const { read, mode, local } = await page.evaluate(P => {
    const { syncedStorage, isServerMode } = window.workspace
    syncedStorage.setItem(`${P}model_picker_recent`, '["a"]')
    return { read: syncedStorage.getItem(`${P}lora_show_raw`), mode: isServerMode(), local: localStorage.getItem(`${P}model_picker_recent`) }
  }, P)
  assert.equal(read, 'true')
  assert.equal(mode, false)
  assert.equal(local, '["a"]')
  assert.equal(server.reads, 0)
  assert.equal(server.migrations.length, 0)
})

test('writes send only what changed, and writing the same thing sends nothing', async t => {
  const { page, server } = await fixture(t, { serverDocs: [
    { namespace: 'kv', key: 'tool_x__i_1_state', value: { prompt: 'cat', steps: 4 }, rev: 3 },
  ] })
  await activate(page)
  const key = `${P}tool_x__i_1_state`
  await page.evaluate(([key]) => window.workspace.syncedStorage.setItem(key, JSON.stringify({ prompt: 'cat', steps: 4 })), [key])
  await page.waitForTimeout(400)
  assert.equal(server.writes.length, 0, 'unchanged value was sent')

  await page.evaluate(([key]) => window.workspace.syncedStorage.setItem(key, JSON.stringify({ prompt: 'dog', steps: 4 })), [key])
  await expect.poll(() => server.writes.length).toBe(1)
  assert.deepEqual(lastOps(server), [{ namespace: 'kv', key: 'tool_x__i_1_state', set: { prompt: 'dog' }, unset: [] }])
})

test('another client\'s change applies, except a field with an unsent edit here', async t => {
  const { page, server } = await fixture(t, { serverDocs: [
    { namespace: 'kv', key: 'tool_x__i_1_state', value: { prompt: 'cat', steps: 4 }, rev: 3 },
  ] })
  await activate(page)
  const result = await page.evaluate(P => {
    const { syncedStorage, handleWorkspaceEvent, getDoc } = window.workspace
    const key = `${P}tool_x__i_1_state`
    const heard = []
    syncedStorage.subscribe(key, (value, change) => heard.push(change.changedKeys))
    syncedStorage.setItem(key, JSON.stringify({ prompt: 'mine', steps: 4 }), { delayMs: 60000 })
    handleWorkspaceEvent({ origin: 'other', changes: [
      { namespace: 'kv', key: 'tool_x__i_1_state', rev: 4, set: { prompt: 'theirs', steps: 9 }, unset: [] },
    ] })
    return { doc: getDoc('kv', 'tool_x__i_1_state'), heard }
  }, P)
  assert.deepEqual(result.doc, { prompt: 'mine', steps: 9 })
  assert.deepEqual(result.heard, [['steps']])
  assert.equal(server.writes.length, 0)
})

test('this client\'s own event and a stale event are ignored', async t => {
  const { page } = await fixture(t, { serverDocs: [
    { namespace: 'kv', key: 'k', value: { a: 1 }, rev: 5 },
  ] })
  await activate(page)
  const value = await page.evaluate(() => {
    const { handleWorkspaceEvent, getDoc } = window.workspace
    handleWorkspaceEvent({ origin: 'other', changes: [{ namespace: 'kv', key: 'k', rev: 5, set: { a: 2 }, unset: [] }] })
    return getDoc('kv', 'k')
  })
  assert.deepEqual(value, { a: 1 })
})

test('changes made while the server is unreachable are kept, and survive a restart', async t => {
  const { page, server } = await fixture(t, { serverDocs: [
    { namespace: 'kv', key: 'chat_1_draft', value: { text: 'hi', attachments: [] }, rev: 2 },
  ] })
  await activate(page)
  server.fail = true
  await page.evaluate(P => window.workspace.syncedStorage.setItem(`${P}chat_1_draft`, JSON.stringify({ text: 'offline', attachments: [] })), P)
  await expect.poll(() => page.evaluate(P => localStorage.getItem(`${P}workspace_outbox`), P)).toContain('offline')

  server.fail = false
  await page.reload()
  await page.addScriptTag({ content: code })
  await activate(page)
  await expect.poll(() => server.writes.length).toBeGreaterThan(0)
  assert.deepEqual(lastOps(server)[0].set, { text: 'offline' })
  await expect.poll(() => page.evaluate(P => localStorage.getItem(`${P}workspace_outbox`), P)).toBeNull()
})

test('leaving a profile sends what\'s unsent there, and none of it follows the window', async t => {
  const { page, server } = await fixture(t, { serverDocs: [
    { namespace: 'kv', key: 'k', value: { a: 1 }, rev: 2 },
  ] })
  await activate(page)
  server.docs = [{ namespace: 'kv', key: 'k', value: { a: 100 }, rev: 9 }]
  const seenProfile = page.waitForRequest(r => r.url().endsWith('/api/workspace/docs'))
  await page.evaluate(([P]) => {
    const { syncedStorage, setCurrentProfileId } = window.workspace
    // Tool views save what's pending when told the profile is about to change.
    window.addEventListener('profile-will-change', () => {
      syncedStorage.setItem(`${P}k`, JSON.stringify({ a: 2 }), { delayMs: 60000 })
    })
    setCurrentProfileId('profile-other')
  }, [P])
  const request = await seenProfile
  assert.equal(request.headers()['x-profile-id'], PROFILE, 'sent to the profile it was made in')
  assert.deepEqual(request.postDataJSON().ops[0].set, { a: 2 })
  await activate(page)
  assert.deepEqual(await page.evaluate(() => window.workspace.getDoc('kv', 'k')), { a: 100 })
  await page.waitForTimeout(300)
  assert.equal(server.writes.length, 1)
})

test('a saved copy of what was sent doesn\'t come back after being acknowledged', async t => {
  const { page, server } = await fixture(t, { serverDocs: [{ namespace: 'kv', key: 'k', value: { a: 1 }, rev: 2 }] })
  await activate(page)
  server.fail = true
  await page.evaluate(P => window.workspace.syncedStorage.setItem(`${P}k`, JSON.stringify({ a: 2 })), P)
  await expect.poll(() => page.evaluate(P => localStorage.getItem(`${P}workspace_outbox`), P)).toContain('"a":2')
  server.fail = false
  await page.evaluate(() => window.workspace.detachProfile())
  await expect.poll(() => server.writes.length).toBe(1)
  await expect.poll(() => page.evaluate(P => localStorage.getItem(`${P}workspace_outbox`), P)).toBeNull()
})

test('a tool state change arriving tells listeners what was held before', async t => {
  const { page } = await fixture(t, { serverDocs: [
    { namespace: 'kv', key: 'k', value: { a: 1, b: 2 }, rev: 2 },
  ] })
  await activate(page)
  const previous = await page.evaluate(P => {
    const { syncedStorage, handleWorkspaceEvent } = window.workspace
    let seen
    syncedStorage.subscribe(`${P}k`, (value, change) => { seen = change.previous })
    handleWorkspaceEvent({ origin: 'other', changes: [{ namespace: 'kv', key: 'k', rev: 3, set: { a: 9 }, unset: [] }] })
    return seen
  }, P)
  assert.deepEqual(previous, { a: 1, b: 2 })
})

const legacyStore = {
  [`${P}workspace_tabs`]: JSON.stringify([
    { id: 'tool:t:i:7', type: 'tool', entityId: 't', pinned: true, displayOrder: 0, displayName: 'T', instanceId: '7', feedScope: 't__i_7' },
    { id: 'chat:4', type: 'chat', entityId: '4', pinned: false, displayOrder: 1, displayName: 'C' },
  ]),
  [`${P}tool_t__i_7_state`]: JSON.stringify({ prompt: 'keep' }),
  [`${P}tool_t__i_7_global`]: JSON.stringify({ prompt: 'duplicate' }),
  [`${P}tool_t__i_99_state`]: JSON.stringify({ prompt: 'closed tab' }),
  [`${P}lorapool_t`]: JSON.stringify({ groups: [], ungrouped: [] }),
  [`${P}sidebar_width`]: '400',
  [`${P}last_route`]: '/browse',
  [`stimma_${BUNDLE}_default_global_pin_cache`]: '{"secret":"1234"}',
  [`stimma_${BUNDLE}_default_profile-other_workspace_tabs`]: '[{"id":"chat:9"}]',
  [`stimma_${BUNDLE}_default_profile-other_tool_t__i_7_state`]: '{"prompt":"another profile"}',
  [`stimma_ai.stimma.other_default_${PROFILE}_lorapool_t`]: '{"groups":[1]}',
}

test('a desktop uploads its workspace by the allow-list, once', async t => {
  const { page, server } = await fixture(t, { local: legacyStore })
  await activate(page)
  assert.equal(server.migrations.length, 1)
  const uploaded = Object.fromEntries(server.migrations[0].docs.map(doc => [doc.key, doc.value]))
  assert.deepEqual(Object.keys(uploaded).sort(), ['chat:4', 'lorapool_t', 'tool:t:i:7', 'tool_t__i_7_state'])
  assert.deepEqual(uploaded.tool_t__i_7_state, { prompt: 'keep' })
  assert.ok(!JSON.stringify(server.migrations[0]).includes('1234'), 'a PIN left the client')

  // Migrated local copies for this profile are cleared after verified migration;
  // device-only keys, other profiles' keys, and the migration marker stay put.
  const remaining = await page.evaluate(({ P, BUNDLE }) => ({
    tabs: localStorage.getItem(`${P}workspace_tabs`),
    toolState: localStorage.getItem(`${P}tool_t__i_7_state`),
    lorapool: localStorage.getItem(`${P}lorapool_t`),
    marker: localStorage.getItem(`${P}workspace_migrated`),
    sidebar: localStorage.getItem(`${P}sidebar_width`),
    otherProfileTabs: localStorage.getItem(`stimma_${BUNDLE}_default_profile-other_workspace_tabs`),
  }), { P, BUNDLE })
  assert.equal(remaining.tabs, null)
  assert.equal(remaining.toolState, null)
  assert.equal(remaining.lorapool, null)
  assert.equal(remaining.marker, 'claimed')
  assert.equal(remaining.sidebar, '400')
  assert.equal(remaining.otherProfileTabs, '[{"id":"chat:9"}]')

  await page.reload()
  await page.addScriptTag({ content: code })
  await activate(page)
  assert.equal(server.migrations.length, 1)
})

test('a phone never uploads, whatever it holds', async t => {
  const { page, server } = await fixture(t, { kind: 'android', local: legacyStore })
  await activate(page)
  assert.equal(server.migrations.length, 0)
  assert.equal(await page.evaluate(() => window.workspace.isServerMode()), true)
})

test('a client with no tabs claims nothing', async t => {
  const { page, server } = await fixture(t, { local: { [`${P}lorapool_t`]: '{"groups":[]}' } })
  await activate(page)
  assert.equal(server.migrations.length, 0)
})

test('a failed upload is retried next launch', async t => {
  const { page, server } = await fixture(t, { local: legacyStore })
  await page.route('**/api/workspace/migrate', route => route.abort())
  await activate(page)
  assert.equal(await page.evaluate(P => localStorage.getItem(`${P}workspace_migrated`), P), null)
  await page.unroute('**/api/workspace/migrate')
  await activate(page)
  assert.equal(server.migrations.length, 1)
  assert.equal(await page.evaluate(P => localStorage.getItem(`${P}workspace_migrated`), P), 'claimed')
})

test('a batch whose answer was lost is resent whole under its id, and a duplicate rereads', async t => {
  const { page, server } = await fixture(t, { serverDocs: [{ namespace: 'kv', key: 'k', value: { a: 1 }, rev: 2 }] })
  await activate(page)
  // The server commits the first send, but its answer never arrives.
  let lose = true
  await page.route('**/api/workspace/docs', async route => {
    const body = route.request().postDataJSON()
    server.writes.push(body)
    if (lose) {
      lose = false
      return route.abort()
    }
    const duplicate = server.writes.filter(w => w.batch_id === body.batch_id).length > 1
    return route.fulfill({ contentType: 'application/json', body: JSON.stringify({ changes: [], duplicate }) })
  })
  await page.evaluate(P => window.workspace.syncedStorage.setItem(`${P}k`, JSON.stringify({ a: 2 })), P)
  await expect.poll(() => server.writes.length).toBe(1)
  // A newer local edit doesn't fold into the batch already sent.
  await page.evaluate(P => window.workspace.syncedStorage.setItem(`${P}k`, JSON.stringify({ a: 2, b: 3 }), { delayMs: 0 }), P)
  // Meanwhile another device replaced the value the lost batch wrote.
  server.docs = [{ namespace: 'kv', key: 'k', value: { a: 9 }, rev: 4 }]
  const reads = server.reads
  await page.evaluate(() => window.workspace.rehydrate())
  await expect.poll(() => server.writes.length, { timeout: 6000 }).toBeGreaterThanOrEqual(3)
  const [first, resent, next] = server.writes
  assert.ok(first.batch_id)
  assert.equal(resent.batch_id, first.batch_id)
  assert.deepEqual(resent.ops, first.ops)
  assert.notEqual(next.batch_id, first.batch_id)
  assert.deepEqual(next.ops, [{ namespace: 'kv', key: 'k', set: { b: 3 }, unset: [] }])
  await expect.poll(() => server.reads).toBeGreaterThan(reads + 1)
})

test('a saved outbox keeps a sent batch\'s id, and folds repeated ops for one document', async t => {
  const outbox = JSON.stringify([
    { batch: 'sent-1', ops: [{ namespace: 'kv', key: 'k', set: { a: 2 }, unset: [] }] },
    { namespace: 'kv', key: 'j', set: { x: 1 }, unset: [] },
    { namespace: 'kv', key: 'j', set: { y: 2 }, unset: [] },
  ])
  const { page, server } = await fixture(t, {
    local: { [`${P}workspace_outbox`]: outbox },
    serverDocs: [
      { namespace: 'kv', key: 'k', value: { a: 1 }, rev: 2 },
      { namespace: 'kv', key: 'j', value: {}, rev: 2 },
    ],
  })
  await activate(page)
  assert.deepEqual(await page.evaluate(() => window.workspace.getDoc('kv', 'j')), { x: 1, y: 2 })
  await expect.poll(() => server.writes.length).toBe(2)
  assert.equal(server.writes[0].batch_id, 'sent-1')
  assert.deepEqual(server.writes[1].ops, [{ namespace: 'kv', key: 'j', set: { x: 1, y: 2 }, unset: [] }])
})

test('a reread or refetch left running by a profile switch touches nothing in the next profile', async t => {
  const { page, server } = await fixture(t, { serverDocs: [{ namespace: 'kv', key: 'k', value: { a: 1 }, rev: 2 }] })
  await activate(page)
  let releaseRead, releaseDoc
  await page.route('**/api/workspace', async route => {
    if (route.request().headers()['x-profile-id'] === PROFILE) await new Promise(resolve => { releaseRead = resolve })
    return route.fallback()
  })
  await page.route('**/api/workspace/docs/kv/big', async route => {
    await new Promise(resolve => { releaseDoc = resolve })
    return route.fulfill({ contentType: 'application/json', body: JSON.stringify({ namespace: 'kv', key: 'big', value: 'old profile', rev: 50 }) })
  })
  void page.evaluate(() => window.workspace.rehydrate())
  await expect.poll(() => typeof releaseRead).toBe('function')
  await page.evaluate(() => window.workspace.handleWorkspaceEvent({ origin: 'other', changes: [
    { namespace: 'kv', key: 'k', rev: 3, set: { a: 5 }, unset: [] },
    { namespace: 'kv', key: 'big', rev: 50, refetch: true },
  ] }))
  await expect.poll(() => typeof releaseDoc).toBe('function')
  // The next profile holds `k` too; the old read's bookkeeping mustn't hide it.
  server.docs = [{ namespace: 'kv', key: 'k', value: { other: true }, rev: 1 }]
  await page.evaluate(() => window.workspace.setCurrentProfileId('profile-other'))
  await expect.poll(() => page.evaluate(() => window.workspace.getDoc('kv', 'k'))).toEqual({ other: true })
  releaseDoc()
  releaseRead()
  await page.waitForTimeout(200)
  assert.equal(await page.evaluate(() => window.workspace.getDoc('kv', 'big')), undefined)
  assert.deepEqual(await page.evaluate(() => window.workspace.getDoc('kv', 'k')), { other: true })
})

test('what a switch leaves unsent is saved at once, and resent under its id next visit', async t => {
  const { page, server } = await fixture(t, { serverDocs: [{ namespace: 'kv', key: 'k', value: { a: 1 }, rev: 2 }] })
  await activate(page)
  server.fail = true
  await page.evaluate(([P]) => {
    const { syncedStorage, setCurrentProfileId } = window.workspace
    syncedStorage.setItem(`${P}k`, JSON.stringify({ a: 2 }), { delayMs: 60000 })
    setCurrentProfileId('profile-other')
  }, [P])
  // Saved before any answer, so a reload straight after the switch keeps it.
  const saved = JSON.parse(await page.evaluate(P => localStorage.getItem(`${P}workspace_outbox`), P))
  assert.equal(saved.length, 1)
  assert.ok(saved[0].batch)
  server.fail = false
  await page.reload()
  await page.evaluate(PROFILE => localStorage.setItem('profileId', PROFILE), PROFILE)
  await page.addScriptTag({ content: code })
  await activate(page)
  await expect.poll(() => server.writes.length).toBe(1)
  assert.equal(server.writes[0].batch_id, saved[0].batch)
  await expect.poll(() => page.evaluate(P => localStorage.getItem(`${P}workspace_outbox`), P)).toBeNull()
})

test('a write left behind that lands while the window is back reading that profile is read again', async t => {
  const { page, server } = await fixture(t, { serverDocs: [{ namespace: 'kv', key: 'k', value: { a: 1 }, rev: 2 }] })
  await activate(page)
  let releaseWrite, written
  const landed = new Promise(resolve => { written = resolve })
  await page.route('**/api/workspace/docs', async route => {
    server.writes.push(route.request().postDataJSON())
    await new Promise(resolve => { releaseWrite = resolve })
    server.docs = [{ namespace: 'kv', key: 'k', value: { a: 2 }, rev: 3 }]
    await route.fulfill({ contentType: 'application/json', body: JSON.stringify({ changes: [] }) })
    written()
  })
  // The read on returning is taken before the write lands, and arrives after its answer.
  let stale = true
  await page.route('**/api/workspace', async route => {
    if (route.request().headers()['x-profile-id'] !== PROFILE || !stale) return route.fallback()
    stale = false
    const before = server.docs
    releaseWrite()
    await landed
    await new Promise(resolve => setTimeout(resolve, 100))
    return route.fulfill({ contentType: 'application/json', body: JSON.stringify({ docs: before, closed_tabs: [], migration: { claimed: false } }) })
  })
  await page.evaluate(([P]) => {
    const { syncedStorage, setCurrentProfileId } = window.workspace
    syncedStorage.setItem(`${P}k`, JSON.stringify({ a: 2 }), { delayMs: 60000 })
    setCurrentProfileId('profile-other')
  }, [P])
  await expect.poll(() => typeof releaseWrite).toBe('function')
  await page.evaluate(PROFILE => window.workspace.setCurrentProfileId(PROFILE), PROFILE)
  await expect.poll(() => page.evaluate(() => window.workspace.getDoc('kv', 'k'))).toEqual({ a: 2 })
  assert.equal(server.writes.length, 1)
})

test('a write acknowledged while a reread is out isn\'t undone by that reread', async t => {
  const { page, server } = await fixture(t, { serverDocs: [{ namespace: 'kv', key: 'k', value: { a: 1 }, rev: 2 }] })
  await activate(page)
  const before = server.docs
  let releaseRead
  await page.route('**/api/workspace', async route => {
    await new Promise(resolve => { releaseRead = resolve })
    return route.fulfill({ contentType: 'application/json', body: JSON.stringify({ docs: before, closed_tabs: [], migration: { claimed: false } }) })
  })
  void page.evaluate(() => window.workspace.rehydrate())
  await expect.poll(() => typeof releaseRead).toBe('function')
  await page.evaluate(P => window.workspace.syncedStorage.removeItem(`${P}k`), P)
  await expect.poll(() => server.writes.length).toBe(1)
  await page.waitForTimeout(100)
  releaseRead()
  await page.waitForTimeout(200)
  assert.equal(await page.evaluate(() => window.workspace.getDoc('kv', 'k')), undefined)
})

test('a reread that skipped a just-acknowledged document reads again for its other fields', async t => {
  const { page, server } = await fixture(t, { serverDocs: [{ namespace: 'kv', key: 'k', value: { a: 1, b: 1 }, rev: 2 }] })
  await activate(page)
  let releaseRead
  let first = true
  await page.route('**/api/workspace', async route => {
    if (!first) return route.fallback()
    first = false
    // Taken before this client's write of `a`, carrying another client's `b`.
    const body = JSON.stringify({ docs: [{ namespace: 'kv', key: 'k', value: { a: 1, b: 2 }, rev: 3 }], closed_tabs: [], migration: { claimed: false } })
    await new Promise(resolve => { releaseRead = resolve })
    return route.fulfill({ contentType: 'application/json', body })
  })
  void page.evaluate(() => window.workspace.rehydrate())
  await expect.poll(() => typeof releaseRead).toBe('function')
  await page.evaluate(P => window.workspace.syncedStorage.setItem(`${P}k`, JSON.stringify({ a: 5, b: 1 })), P)
  await expect.poll(() => server.writes.length).toBe(1)
  server.docs = [{ namespace: 'kv', key: 'k', value: { a: 5, b: 2 }, rev: 4 }]
  await page.waitForTimeout(100)
  releaseRead()
  await expect.poll(() => page.evaluate(() => window.workspace.getDoc('kv', 'k'))).toEqual({ a: 5, b: 2 })
})

test('S6: mid-migration and mid-snapshot profile switches still carry the captured profile header', async t => {
  const OTHER = 'profile-other'

  // 1) Synchronous switch right after activateWorkspace() starts POST /api/workspace/migrate.
  const { page } = await fixture(t, {
    local: {
      [`${P}workspace_tabs`]: JSON.stringify([{ id: 'tool:comfyui:flux:7', type: 'tool', instanceId: '7' }]),
      [`${P}tool_comfyui_flux__i_7_state`]: JSON.stringify({ prompt: 'profile-a-prompt' }),
    },
  })

  const migrateHeaders = []
  await page.route('**/api/workspace/migrate', async route => {
    migrateHeaders.push(route.request().headers()['x-profile-id'])
    return route.fulfill({ contentType: 'application/json', body: JSON.stringify({ applied: true, repeat: false, stats: {} }) })
  })

  const snapshotHeaders = []
  await page.route('**/api/workspace', async route => {
    const hdr = route.request().headers()['x-profile-id']
    snapshotHeaders.push(hdr)
    return route.fulfill({
      contentType: 'application/json',
      body: JSON.stringify({
        docs: [{ namespace: 'kv', key: 'profile_marker', value: { owner: hdr }, rev: snapshotHeaders.length }],
        closed_tabs: [],
        migration: { claimed: true },
      }),
    })
  })

  await page.evaluate(OTHER => {
    window.__migrateAct = window.workspace.activateWorkspace({ workspace_sync: 1 })
    window.workspace.setCurrentProfileId(OTHER)
  }, OTHER)

  await page.evaluate(() => window.__migrateAct)
  await expect.poll(() => page.evaluate(() => window.workspace.getDoc('kv', 'profile_marker'))).toEqual({ owner: OTHER })
  assert.deepEqual(migrateHeaders, [PROFILE])
  assert.deepEqual(snapshotHeaders, [OTHER])
  assert.equal(await page.evaluate(P => localStorage.getItem(`${P}workspace_migrated`), P), null)

  // 2) Switch right after activateWorkspace() enters readSnapshot(PROFILE) (already migrated)
  // before Axios request interceptors run.
  const { page: page2 } = await fixture(t, {
    local: {
      [`${P}workspace_migrated`]: 'archived',
    },
  })
  const snapHeaders2 = []
  await page2.route('**/api/workspace', async route => {
    const hdr = route.request().headers()['x-profile-id']
    snapHeaders2.push(hdr)
    return route.fulfill({
      contentType: 'application/json',
      body: JSON.stringify({
        docs: [{ namespace: 'kv', key: 'profile_marker', value: { owner: hdr }, rev: snapHeaders2.length }],
        closed_tabs: [],
        migration: { claimed: true },
      }),
    })
  })

  await page2.evaluate(async OTHER => {
    window.__snapAct = window.workspace.activateWorkspace({ workspace_sync: 1 })
    // Let migrateIfNeeded's already-resolved promise resume into readSnapshot(PROFILE),
    // then switch before Axios's request interceptor runs.
    await Promise.resolve()
    window.workspace.setCurrentProfileId(OTHER)
  }, OTHER)

  await page2.evaluate(() => window.__snapAct)
  await expect.poll(() => page2.evaluate(() => window.workspace.getDoc('kv', 'profile_marker'))).toEqual({ owner: OTHER })
  assert.deepEqual(snapHeaders2, [PROFILE, OTHER])
})

test('S6: activation-driven IndexedDB blob upload sends captured GET/PUT headers and never pollutes the next profile', async t => {
  const OTHER = 'profile-other'
  const P_OTHER = `stimma_${BUNDLE}_default_${OTHER}_`
  const blobKeyA = `${P}tool_comfyui_flux__i_7_mask`
  const blobKeyB = `${P_OTHER}tool_comfyui_flux__i_9_mask`

  const { page } = await fixture(t, {
    local: {
      [`${P}workspace_tabs`]: JSON.stringify([{ id: 'tool:comfyui:flux:7', type: 'tool', instanceId: '7' }]),
      [`${P}tool_comfyui_flux__i_7_state`]: JSON.stringify({ prompt: 'profile-a-prompt' }),
    },
  })

  // Seed real IndexedDB blobs for both PROFILE and OTHER before activation.
  await page.evaluate(async ({ blobKeyA, blobKeyB }) => {
    await window.workspace.putBlob(blobKeyA, 'data:image/png;base64,MASK_A')
    await window.workspace.putBlob(blobKeyB, 'data:image/png;base64,MASK_B')
  }, { blobKeyA, blobKeyB })

  const migrateHeaders = []
  await page.route('**/api/workspace/migrate', async route => {
    migrateHeaders.push(route.request().headers()['x-profile-id'])
    return route.fulfill({
      contentType: 'application/json',
      body: JSON.stringify({ applied: true, repeat: false, stats: {} }),
    })
  })

  const snapshotHeaders = []
  await page.route('**/api/workspace', async route => {
    const hdr = route.request().headers()['x-profile-id']
    snapshotHeaders.push(hdr)
    return route.fulfill({
      contentType: 'application/json',
      body: JSON.stringify({
        docs: [{ namespace: 'kv', key: 'profile_marker', value: { owner: hdr }, rev: snapshotHeaders.length }],
        closed_tabs: [],
        migration: { claimed: true },
      }),
    })
  })

  const blobHeaders = []
  let releaseBlob
  await page.route('**/api/workspace/blobs/**', async route => {
    blobHeaders.push(route.request().headers()['x-profile-id'])
    await new Promise(resolve => { releaseBlob = resolve })
    return route.fulfill({
      contentType: 'application/json',
      body: JSON.stringify({
        changes: [{ namespace: 'blob', key: 'tool_comfyui_flux__i_7_mask', rev: 9 }],
      }),
    })
  })

  // Drive migration, snapshot read, and IndexedDB blob upload through activateWorkspace().
  await page.evaluate(() => {
    window.__profileAActivation = window.workspace.activateWorkspace({ workspace_sync: 1 })
  })

  await expect.poll(() => typeof releaseBlob).toBe('function')
  assert.deepEqual(migrateHeaders, [PROFILE])
  assert.deepEqual(snapshotHeaders, [PROFILE])
  assert.deepEqual(blobHeaders, [PROFILE])

  // Switch to OTHER while PROFILE's PUT /api/workspace/blobs/... is in flight, and wait
  // for OTHER to finish hydrating its own workspace snapshot.
  await page.evaluate(OTHER => window.workspace.setCurrentProfileId(OTHER), OTHER)
  await expect.poll(() => page.evaluate(() => window.workspace.getDoc('kv', 'profile_marker'))).toEqual({ owner: OTHER })
  assert.deepEqual(snapshotHeaders, [PROFILE, OTHER])

  // Release the held PUT and deterministically await PROFILE's activation promise to settle.
  releaseBlob()
  await page.evaluate(() => window.__profileAActivation)

  // PROFILE's late PUT response must NOT pollute OTHER's in-memory docs or wipe IndexedDB blobs.
  assert.equal(
    await page.evaluate(() => window.workspace.getDoc('blob', 'tool_comfyui_flux__i_7_mask')),
    undefined,
  )
  assert.deepEqual(
    await page.evaluate(() => window.workspace.getDoc('kv', 'profile_marker')),
    { owner: OTHER },
  )
  assert.equal(await page.evaluate(P => localStorage.getItem(`${P}workspace_blobs_migrated`), P), null)
  assert.equal(await page.evaluate(P => localStorage.getItem(`${P}stimma_privacy_sweep_v1`), P), null)
  const remainingBlobs = await page.evaluate(() => window.workspace.listBlobKeys())
  assert.ok(remainingBlobs.includes(blobKeyA), 'PROFILE blob should remain until retried')
  assert.ok(remainingBlobs.includes(blobKeyB), 'OTHER blob must remain untouched')
})
