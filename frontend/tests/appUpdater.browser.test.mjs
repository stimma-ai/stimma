// The desktop update check against a server that refuses preferences, as it
// does once a PIN-protected profile has auto-locked behind a hidden window.
import assert from 'node:assert/strict'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { build } from 'vite'
import { chromium } from '@playwright/test'

const buildResult = await build({
  configFile: false, root: fileURLToPath(new URL('..', import.meta.url)), logLevel: 'silent',
  define: { 'process.env.NODE_ENV': '"production"' },
  css: { postcss: { plugins: [] } },
  build: { write: false, minify: false, lib: {
    entry: fileURLToPath(new URL('./fixtures/appUpdater.ts', import.meta.url)), formats: ['iife'], name: 'AppUpdaterTest',
  } },
})
const script = (Array.isArray(buildResult) ? buildResult : [buildResult]).flatMap(r => r.output).find(item => item.type === 'chunk').code

const POLICY = 'app_updates_policy'
const LAST_CHECK = 'app_updates_last_checked_at'

async function fixture(t, { locked = false, prefs = {} } = {}) {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  const server = { locked, prefs, writes: [] }
  await page.route('**/*', async route => {
    const request = route.request()
    const url = new URL(request.url())
    if (url.pathname === '/') return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div>' })
    const headers = { 'access-control-allow-origin': '*', 'access-control-allow-headers': '*', 'access-control-allow-methods': '*' }
    if (request.method() === 'OPTIONS') return route.fulfill({ status: 204, headers })
    const key = url.pathname.match(/^\/api\/preferences\/(.+)$/)?.[1]
    if (!key) return route.fulfill({ status: 404, headers, json: {} })
    if (request.method() === 'PUT') server.writes.push(key)
    if (server.locked) return route.fulfill({ status: 403, headers, json: { detail: 'PIN required', requires_pin: true } })
    if (request.method() === 'PUT') {
      server.prefs[key] = request.postDataJSON()
      return route.fulfill({ headers, json: { status: 'success', key } })
    }
    if (!(key in server.prefs)) return route.fulfill({ status: 404, headers, json: { detail: 'Preference not found' } })
    return route.fulfill({ headers, json: { key, value: server.prefs[key] } })
  })
  await page.goto('http://updater.test/')
  await page.evaluate(() => {
    window.nativeChecks = 0
    const update = { version: '1.1.0', download: async () => {}, install: async () => {}, close: async () => {} }
    const calls = { kind: 'electron', getBackendPort: async () => 1, getAppVersion: async () => '1.0.0',
      checkForUpdate: async () => { window.nativeChecks++; return update } }
    window.stimmaDesktop = new Proxy(calls, { get: (target, key) => key in target ? target[key] : async () => null })
  })
  await page.addScriptTag({ content: script })
  await page.evaluate(() => window.appUpdater.start())
  return {
    page, server,
    check: () => page.evaluate(() => window.appUpdater.check('auto')),
    snapshot: () => page.evaluate(() => window.appUpdater.snapshot()),
    nativeChecks: () => page.evaluate(() => window.nativeChecks),
  }
}

test('a check after the profile locks still stages the update', async t => {
  const { page, server, check, snapshot } = await fixture(t, { prefs: { [POLICY]: { mode: 'automatic' } } })
  await page.evaluate(() => window.appUpdater.load())
  server.locked = true
  await check()
  await page.waitForFunction(() => window.appUpdater.snapshot().staged === '1.1.0')
  assert.ok((await snapshot()).lastCheckedAt)
})

test('a locked profile keeps the last known policy', async t => {
  const { page, server, check, snapshot } = await fixture(t, { prefs: { [POLICY]: { mode: 'prompt_all' } } })
  await page.evaluate(() => window.appUpdater.load())
  server.locked = true
  await check()
  const after = await snapshot()
  assert.equal(after.policy, 'prompt_all')
  assert.equal(after.available, '1.1.0', 'the update is offered')
  assert.equal(after.staged, null, 'but not installed')
})

test('a check that never read the preferences uses the default policy without saving it', async t => {
  const { page, server, check, snapshot } = await fixture(t, { locked: true })
  await check()
  await page.waitForFunction(() => window.appUpdater.snapshot().staged === '1.1.0')
  assert.equal((await snapshot()).policy, 'automatic')
  assert.ok(!server.writes.includes(POLICY))
})

test('the stored policy applies once preferences are readable again', async t => {
  const stored = { [POLICY]: { mode: 'manual' }, [LAST_CHECK]: { checked_at: '2020-01-01T00:00:00.000Z' } }
  const { server, check, snapshot, nativeChecks } = await fixture(t, { locked: true, prefs: stored })
  await check()
  assert.equal(await nativeChecks(), 1)
  const checkedAt = (await snapshot()).lastCheckedAt
  server.locked = false
  await check()
  const after = await snapshot()
  assert.equal(after.policy, 'manual')
  assert.equal(await nativeChecks(), 1, 'manual mode makes no scheduled checks')
  assert.equal(after.lastCheckedAt, checkedAt, 'an older stored time does not replace this one')
  assert.deepEqual(server.prefs[POLICY], { mode: 'manual' })
})
